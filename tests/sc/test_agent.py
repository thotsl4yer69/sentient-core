"""sc-agent (sc/agent.py): Home Assistant's Ollama integration talking to sc-core."""

import json

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from sc import agent


def test_last_user_text_drops_system_and_history():
    msgs = [{"role": "system", "content": "You are a voice assistant for Home Assistant."},
            {"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"},
            {"role": "user", "content": " turn on the tv "}]
    assert agent.last_user_text(msgs) == "turn on the tv"
    assert agent.last_user_text([]) == ""


def test_load_token(tmp_path):
    f = tmp_path / "tokens"
    f.write_text("# user scopes token\nfeed background " + "f" * 40 + "\njack chat " + "j" * 40 + "\n")
    assert agent.load_token(f, "jack") == "j" * 40
    with pytest.raises(LookupError):
        agent.load_token(f, "feed")


async def _fake_core(request: web.Request):
    body = await request.json()
    assert body["messages"] == [{"role": "user", "content": "what is two plus two"}]
    assert request.headers["Authorization"] == "Bearer tok"
    resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "X-SC-Turn-Id": "t-1"})
    await resp.prepare(request)
    for piece in ("Four", "."):
        chunk = {"choices": [{"delta": {"content": piece}}]}
        await resp.write(b"data: " + json.dumps(chunk).encode() + b"\n\n")
    await resp.write(b"data: [DONE]\n\n")
    return resp


@pytest.mark.asyncio
async def test_chat_streams_ollama_frames():
    core = web.Application()
    core.router.add_post("/v1/chat/completions", _fake_core)
    async with TestServer(core) as core_srv:
        cfg = agent.Config(token="tok", core=f"{core_srv.host}:{core_srv.port}", allow=frozenset())
        async with TestClient(TestServer(agent.make_app(cfg))) as client:
            tags = await (await client.get("/api/tags")).json()
            assert tags["models"][0]["model"] == "cortana:latest"
            r = await client.post("/api/chat", json={"model": "cortana:latest", "messages": [
                {"role": "system", "content": "ignored"}, {"role": "user", "content": "what is two plus two"}]})
            lines = [json.loads(x) for x in (await r.text()).splitlines() if x]
            assert "".join(f["message"]["content"] for f in lines) == "Four."
            assert lines[-1]["done"] is True and lines[-1]["done_reason"] == "stop"
            r = await client.post("/api/chat", json={"stream": False, "messages": [
                {"role": "user", "content": "what is two plus two"}]})
            assert (await r.json())["message"]["content"] == "Four."


@pytest.mark.asyncio
async def test_refuses_other_addresses():
    cfg = agent.Config(token="tok", allow=frozenset({"192.168.1.143"}))
    async with TestClient(TestServer(agent.make_app(cfg))) as client:
        assert (await client.get("/api/tags")).status == 403


@pytest.mark.asyncio
async def test_ps_reports_the_loaded_model_on_the_gpu(tmp_path):
    """sc-llm offloads every layer (--n-gpu-layers 999): /api/ps must not say nothing is on the GPU."""
    (tmp_path / "models").mkdir()
    (tmp_path / "models" / "qwen.gguf").write_bytes(b"\0" * 4096)
    (tmp_path / "llm.env").write_text('SC_LLM_IMAGE=x\nSC_LLM_MODEL_FILE="qwen.gguf"\n')
    cfg = agent.Config(token="tok", allow=frozenset(), llm_env=tmp_path / "llm.env", models=tmp_path / "models")
    async with TestClient(TestServer(agent.make_app(cfg))) as client:
        m = (await (await client.get("/api/ps")).json())["models"][0]
        assert m["size"] == m["size_vram"] == 4096
    assert agent.loaded_size(tmp_path / "missing.env", tmp_path) == 0
