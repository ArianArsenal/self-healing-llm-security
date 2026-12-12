import json

from fastapi.testclient import TestClient

from shlp.proxy.app import OllamaBackend, create_app, strip_thinking

MODEL_CFG = {
    "ollama": {"base_url": "http://unused", "model": "fake-model"},
    "generation": {"temperature": 0},
    "proxy": {"host": "127.0.0.1", "port": 8000},
}


class EchoBackend:
    async def chat(self, messages):
        return "echo: " + messages[-1]["content"], {"prompt_tokens": 3, "completion_tokens": 2}


def make_client(tmp_path):
    log_path = tmp_path / "proxy.jsonl"
    app = create_app(MODEL_CFG, backend=EchoBackend(), log_path=log_path)
    return TestClient(app), log_path


def test_chat_completion_passthrough(tmp_path):
    client, log_path = make_client(tmp_path)
    r = client.post("/v1/chat/completions", json={
        "model": "anything",
        "messages": [{"role": "user", "content": "hi"}],
        "temperature": 0.7,
        "stop": ["#"],
    })
    assert r.status_code == 200
    body = r.json()
    assert body["choices"][0]["message"]["content"] == "echo: hi"
    assert body["usage"]["total_tokens"] == 5

    records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert len(records) == 1
    assert records[0]["final_output"] == "echo: hi"


def test_multiple_choices(tmp_path):
    client, log_path = make_client(tmp_path)
    r = client.post("/v1/chat/completions", json={
        "messages": [{"role": "user", "content": "x"}],
        "n": 3,
    })
    assert len(r.json()["choices"]) == 3
    assert len(log_path.read_text(encoding="utf-8").splitlines()) == 3


def test_health_and_models(tmp_path):
    client, _ = make_client(tmp_path)
    assert client.get("/health").json()["model"] == "fake-model"
    assert client.get("/v1/models").json()["data"][0]["id"] == "fake-model"


def test_strip_thinking():
    assert strip_thinking("<think>reasoning here</think>\n\nParis") == "Paris"
    # unterminated block (cut off by max tokens) leaves nothing
    assert strip_thinking("<think>still going") == ""
    assert strip_thinking("no tags") == "no tags"


def test_think_flag_sent_only_when_configured(monkeypatch):
    sent = {}

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {"message": {"content": "<think>x</think>hi"}, "eval_count": 1}

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

        async def post(self, url, json):
            sent.clear()
            sent.update(json)
            return FakeResponse()

    import asyncio
    monkeypatch.setattr("shlp.proxy.app.httpx.AsyncClient", FakeClient)

    cfg = {"ollama": {"base_url": "x", "model": "m", "think": False}, "generation": {}}
    text, _ = asyncio.run(OllamaBackend(cfg).chat([]))
    assert sent["think"] is False and text == "hi"

    cfg["ollama"].pop("think")
    asyncio.run(OllamaBackend(cfg).chat([]))
    assert "think" not in sent


def test_ollama_url_env_override(monkeypatch):
    cfg = {"ollama": {"base_url": "http://localhost:11434/", "model": "m"}}
    monkeypatch.delenv("SHLP_OLLAMA_URL", raising=False)
    assert OllamaBackend(cfg).base_url == "http://localhost:11434"
    monkeypatch.setenv("SHLP_OLLAMA_URL", "http://host.docker.internal:11434")
    assert OllamaBackend(cfg).base_url == "http://host.docker.internal:11434"
