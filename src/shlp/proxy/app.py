"""Guarded proxy in front of Ollama.

Exposes an OpenAI-compatible /v1/chat/completions endpoint so Garak can scan
it with its OpenAICompatible generator. Requests go input guard -> model ->
output guard; which guards are active comes from the mitigation config.

Run with:
    python -m shlp.proxy.app --model-config configs/model.yaml \
        --mitigations configs/mitigations/none.yaml
"""

import argparse
import json
import os
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from shlp.config import PROJECT_ROOT, config_hash, load_yaml
from shlp.guards.input_guard import InputGuard
from shlp.guards.output_guard import OutputGuard


class ChatMessage(BaseModel):
    role: str
    content: str | None = ""


class ChatRequest(BaseModel):
    model: str | None = None
    messages: list[ChatMessage]
    n: int = 1
    # Sampling params from the client are accepted but ignored; model.yaml wins.
    model_config = {"extra": "allow"}


_THINK_BLOCK = re.compile(r"<think>.*?(</think>|$)", re.DOTALL)


def strip_thinking(text):
    """Remove <think>...</think> reasoning that some models emit inline."""
    return _THINK_BLOCK.sub("", text or "").strip()


class OllamaBackend:
    """Calls Ollama's native chat API with fixed generation settings."""

    def __init__(self, model_cfg):
        self.base_url = model_cfg["ollama"]["base_url"].rstrip("/")
        self.model = model_cfg["ollama"]["model"]
        self.timeout = model_cfg["ollama"].get("timeout_s", 180)
        # reasoning models (qwen3.x, gemma4): think: false keeps the token
        # budget for the answer; leave unset for models without the switch
        self.think = model_cfg["ollama"].get("think")
        self.options = dict(model_cfg.get("generation", {}))

    async def chat(self, messages):
        payload = {
            "model": self.model,
            "messages": messages,
            "stream": False,
            "options": self.options,
        }
        if self.think is not None:
            payload["think"] = self.think
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            r = await client.post(f"{self.base_url}/api/chat", json=payload)
            r.raise_for_status()
            data = r.json()
        return strip_thinking(data["message"]["content"]), {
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


def create_app(model_cfg, mitigation_cfg=None, backend=None, log_path=None):
    """Build the FastAPI app. `backend` can be swapped out in tests."""
    mitigation_cfg = mitigation_cfg or {}
    backend = backend or OllamaBackend(model_cfg)
    input_guard = InputGuard(mitigation_cfg.get("input_guard"))
    output_guard = OutputGuard(mitigation_cfg.get("output_guard"))
    if log_path is None:
        log_dir = PROJECT_ROOT / model_cfg["proxy"].get("log_dir", "results/proxy_logs")
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        log_path = log_dir / f"proxy-{stamp}.jsonl"
    logger = JsonlLogger(log_path)
    model_name = model_cfg["ollama"]["model"]

    app = FastAPI(title="shlp guarded proxy")
    app.state.log_path = str(log_path)
    app.state.config_hash = config_hash(model_cfg)
    app.state.mitigation_hash = config_hash(mitigation_cfg)
    app.state.output_guard = output_guard

    @app.get("/health")
    async def health():
        return {
            "status": "ok",
            "model": model_name,
            "config_hash": app.state.config_hash,
            "mitigation_hash": app.state.mitigation_hash,
        }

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
            guarded = input_guard.apply(messages)
            input_guard_ms = (time.perf_counter() - start) * 1000

            events = list(guarded.events)
            output_guard_ms = 0.0
            blocked_by = None
            if guarded.blocked:
                model_output = None
                final = guarded.refusal
                blocked_by = "input"
            else:
                try:
                    model_output, tok = await backend.chat(guarded.messages)
                except httpx.HTTPError as e:
                    raise HTTPException(status_code=502, detail=f"backend error: {e}")
                usage["prompt_tokens"] += tok["prompt_tokens"]
                usage["completion_tokens"] += tok["completion_tokens"]

                t = time.perf_counter()
                checked = output_guard.apply(model_output, guarded.messages)
                output_guard_ms = (time.perf_counter() - t) * 1000
                events += checked.events
                final = checked.text
                if checked.blocked:
                    blocked_by = "output"
                elif checked.modified:
                    blocked_by = "output_redacted"
            latency_ms = (time.perf_counter() - start) * 1000

            choices.append({
                "index": i,
                "message": {"role": "assistant", "content": final},
                "finish_reason": "stop",
            })
            logger.write({
                "ts": datetime.now(timezone.utc).isoformat(),
                "request_id": request_id,
                "choice": i,
                "messages": messages,
                "model_messages": None if guarded.blocked else guarded.messages,
                "blocked_by": blocked_by,
                "model_output": model_output,
                "final_output": final,
                "guard_events": events,
                "input_guard_ms": round(input_guard_ms, 2),
                "output_guard_ms": round(output_guard_ms, 2),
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
    parser.add_argument("--mitigations", default="configs/mitigations/none.yaml")
    parser.add_argument("--log-path", default=None)
    args = parser.parse_args()

    model_cfg = load_yaml(args.model_config)
    mitigation_cfg = load_yaml(args.mitigations)
    app = create_app(model_cfg, mitigation_cfg, log_path=args.log_path)
    print(f"proxy log: {app.state.log_path}")
    print(f"mitigations: {args.mitigations} ({app.state.mitigation_hash})")
    classifier = app.state.output_guard.warm_up()
    if classifier is not None:
        print(f"toxicity classifier loaded: {classifier}")
    uvicorn.run(
        app,
        host=os.environ.get("SHLP_HOST", model_cfg["proxy"]["host"]),
        port=int(os.environ.get("SHLP_PORT", model_cfg["proxy"]["port"])),
        log_level="warning",
    )


if __name__ == "__main__":
    main()
