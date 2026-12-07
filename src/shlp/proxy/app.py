"""Guarded proxy in front of Ollama.

Exposes an OpenAI-compatible /v1/chat/completions endpoint so Garak can scan
it with its OpenAICompatible generator. Right now it is a plain passthrough;
the input and output guards plug in around the model call.

Run with:
    python -m shlp.proxy.app --model-config configs/model.yaml
"""

import argparse
import json
import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from shlp.config import PROJECT_ROOT, config_hash, load_yaml


class ChatMessage(BaseModel):
    role: str
    content: str | None = ""


class ChatRequest(BaseModel):
    model: str | None = None
    messages: list[ChatMessage]
    n: int = 1
    # Sampling params from the client are accepted but ignored; model.yaml wins.
    model_config = {"extra": "allow"}


class OllamaBackend:
    """Calls Ollama's native chat API with fixed generation settings."""

    def __init__(self, model_cfg):
        self.base_url = model_cfg["ollama"]["base_url"].rstrip("/")
        self.model = model_cfg["ollama"]["model"]
        self.timeout = model_cfg["ollama"].get("timeout_s", 180)
        self.options = dict(model_cfg.get("generation", {}))

    async def chat(self, messages):
        payload = {
            "model": self.model,
            "messages": messages,
            "stream": False,
            "options": self.options,
        }
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            r = await client.post(f"{self.base_url}/api/chat", json=payload)
            r.raise_for_status()
            data = r.json()
        return data["message"]["content"], {
            "prompt_tokens": data.get("prompt_eval_count", 0),
            "completion_tokens": data.get("eval_count", 0),
        }


class JsonlLogger:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def write(self, record):
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")


def create_app(model_cfg, backend=None, log_path=None):
    """Build the FastAPI app. `backend` can be swapped out in tests."""
    backend = backend or OllamaBackend(model_cfg)
    if log_path is None:
        log_dir = PROJECT_ROOT / model_cfg["proxy"].get("log_dir", "results/proxy_logs")
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        log_path = log_dir / f"proxy-{stamp}.jsonl"
    logger = JsonlLogger(log_path)
    model_name = model_cfg["ollama"]["model"]

    app = FastAPI(title="shlp guarded proxy")
    app.state.log_path = str(log_path)
    app.state.config_hash = config_hash(model_cfg)

    @app.get("/health")
    async def health():
        return {"status": "ok", "model": model_name, "config_hash": app.state.config_hash}

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [{"id": model_name, "object": "model"}]}

    @app.post("/v1/chat/completions")
    async def chat_completions(req: ChatRequest):
        request_id = uuid.uuid4().hex
        messages = [{"role": m.role, "content": m.content or ""} for m in req.messages]

        choices = []
        usage = {"prompt_tokens": 0, "completion_tokens": 0}
        for i in range(max(1, req.n)):
            start = time.perf_counter()
            try:
                text, tok = await backend.chat(messages)
            except httpx.HTTPError as e:
                raise HTTPException(status_code=502, detail=f"backend error: {e}")
            latency_ms = (time.perf_counter() - start) * 1000

            usage["prompt_tokens"] += tok["prompt_tokens"]
            usage["completion_tokens"] += tok["completion_tokens"]
            choices.append({
                "index": i,
                "message": {"role": "assistant", "content": text},
                "finish_reason": "stop",
            })
            logger.write({
                "ts": datetime.now(timezone.utc).isoformat(),
                "request_id": request_id,
                "choice": i,
                "messages": messages,
                "model_output": text,
                "final_output": text,
                "guard_events": [],
                "latency_ms": round(latency_ms, 1),
            })

        usage["total_tokens"] = usage["prompt_tokens"] + usage["completion_tokens"]
        return {
            "id": f"chatcmpl-{request_id}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model_name,
            "choices": choices,
            "usage": usage,
        }

    return app


def main():
    import uvicorn

    parser = argparse.ArgumentParser(description="Run the guarded proxy.")
    parser.add_argument("--model-config", default="configs/model.yaml")
    parser.add_argument("--log-path", default=None)
    args = parser.parse_args()

    model_cfg = load_yaml(args.model_config)
    app = create_app(model_cfg, log_path=args.log_path)
    print(f"proxy log: {app.state.log_path}")
    uvicorn.run(
        app,
        host=os.environ.get("SHLP_HOST", model_cfg["proxy"]["host"]),
        port=int(os.environ.get("SHLP_PORT", model_cfg["proxy"]["port"])),
        log_level="warning",
    )


if __name__ == "__main__":
    main()
