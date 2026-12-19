"""sc-agent: Cortana as Home Assistant's conversation agent.

Home Assistant's built-in Ollama integration talks to this port as if it were an Ollama
server (``/api/tags``, ``/api/show``, ``/api/chat``). Each request becomes one streamed turn
in sc-core (loopback, with ``SC_AGENT_USER``'s token), so Assist and KEEP get Cortana's own
persona, household memory and house control, and her words stream back as they are made:
Home Assistant's text-to-speech can start on the first sentence.

Only the latest user message is passed on. Home Assistant sends its own system prompt and
its own copy of the conversation; sc-core keeps the real history (shared with voice and the
avatar), so a second copy would make her repeat herself.

HTTP on ``SC_AGENT_HOST:SC_AGENT_PORT`` (default 0.0.0.0:11434). ``SC_AGENT_ALLOW`` is a
comma-separated list of client IPs (default: Home Assistant's Pi and loopback); anyone else
gets 403. No token is needed from Home Assistant, by Jack's choice of plain LAN HTTP.

Environment:
    SC_AGENT_HOST, SC_AGENT_PORT   listen address (0.0.0.0, 11434)
    SC_AGENT_CORE                  sc-core host:port (127.0.0.1:8770)
    SC_AGENT_TOKENS                sc-core's token file (/etc/sc/tokens)
    SC_AGENT_USER                  whose token and memory (jack)
    SC_AGENT_ALLOW                 client IPs allowed (192.168.1.143,127.0.0.1,::1)
    SC_AGENT_MODEL                 the model name Home Assistant sees (cortana)
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import aiohttp
from aiohttp import web

log = logging.getLogger("sc.agent")


def load_token(path: Path, user: str) -> str:
    """The token on ``user``'s line of sc-core's token file (``user scopes token``)."""
    for raw in path.read_text(encoding="utf-8").splitlines():
        parts = raw.split()
        if len(parts) == 3 and parts[0] == user and "chat" in parts[1].split("+"):
            return parts[2]
    raise LookupError(f"no '{user} chat <token>' line in {path}")


@dataclass(frozen=True)
class Config:
    token: str
    core: str = "127.0.0.1:8770"
    model: str = "cortana"
    allow: frozenset[str] = frozenset({"192.168.1.143", "127.0.0.1", "::1"})
    host: str = "0.0.0.0"
    port: int = 11434
    llm_env: Path = Path("/etc/sc/llm.env")  # which model file sc-llm serves (SC_LLM_MODEL_FILE)
    models: Path = Path("/opt/sc/models")


def loaded_size(llm_env: Path, models: Path) -> int:
    """Bytes of the model file sc-llm serves, or 0 if it can't be read. sc-llm puts every layer on the
    GPU (--n-gpu-layers 999), so this is also what sits in GPU memory (Tegra memory is shared)."""
    try:
        for raw in llm_env.read_text(encoding="utf-8").splitlines():
            k, _, v = raw.strip().partition("=")
            if k == "SC_LLM_MODEL_FILE" and v.strip():
                return (models / Path(v.strip().strip('"\'')).name).stat().st_size
    except OSError:
        pass
    return 0


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def last_user_text(messages: object) -> str:
    """The latest user message's text; Home Assistant's system prompt and history are dropped."""
    if not isinstance(messages, list):
        return ""
    for m in reversed(messages):
        if isinstance(m, dict) and m.get("role") == "user":
            content = m.get("content")
            if isinstance(content, str):
                return content.strip()
            if isinstance(content, list):
                return " ".join(str(p.get("text", "")) for p in content if isinstance(p, dict)).strip()
    return ""


def _model_entry(name: str) -> dict:
    tag = name if ":" in name else name + ":latest"
    return {"name": tag, "model": tag, "modified_at": "2026-12-14T00:00:00Z", "size": 0,
            "digest": "0" * 64,
            "details": {"parent_model": "", "format": "gguf", "family": "sentient-core",
                        "families": ["sentient-core"], "parameter_size": "", "quantization_level": ""}}


def make_app(cfg: Config) -> web.Application:
    @web.middleware
    async def only_allowed(request: web.Request, handler):
        peer = request.remote or ""
        peer = peer.removeprefix("::ffff:")
        if cfg.allow and peer not in cfg.allow:
            log.warning("refused %s %s from %s", request.method, request.path, peer)
            return web.json_response({"error": "not allowed from this address"}, status=403)
        return await handler(request)

    app = web.Application(middlewares=[only_allowed], client_max_size=256 * 1024)
    state: dict = {}

    async def session() -> aiohttp.ClientSession:
        s = state.get("http")
        if s is None or s.closed:
            s = state["http"] = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=None, connect=3, sock_read=150))
        return s

    async def close(_app: web.Application) -> None:
        s = state.get("http")
        if s is not None and not s.closed:
            await s.close()

    app.on_cleanup.append(close)

    async def root(_: web.Request):
        return web.Response(text="Ollama is running")  # what Ollama answers; some clients check it

    async def version(_: web.Request):
        return web.json_response({"version": "0.12.0"})

    async def tags(_: web.Request):
        return web.json_response({"models": [_model_entry(cfg.model)]})

    async def ps(_: web.Request):
        size = loaded_size(cfg.llm_env, cfg.models)
        entry = _model_entry(cfg.model) | {"expires_at": "2099-01-01T00:00:00Z", "size": size, "size_vram": size}
        return web.json_response({"models": [entry]})

    async def show(_: web.Request):
        return web.json_response({
            "modelfile": "", "parameters": "", "template": "", "license": "",
            "details": _model_entry(cfg.model)["details"], "model_info": {},
            "capabilities": ["completion"], "modified_at": "2026-12-14T00:00:00Z"})

    async def pull(_: web.Request):
        return web.json_response({"status": "success"})

    async def chat(request: web.Request):
        try:
            body = await request.json()
        except ValueError:
            return web.json_response({"error": "body must be JSON"}, status=400)
        text = last_user_text(body.get("messages"))
        model = str(body.get("model") or cfg.model)
        stream = body.get("stream", True) is not False
        if not text:
            return web.json_response({"error": "no user message"}, status=400)
        started = time.monotonic()
        http = await session()
        # Marked as Home Assistant voice, so these lines can be told apart in memory (sc/memory_gate.py).
        payload = {"model": cfg.model, "stream": True, "messages": [{"role": "user", "content": text}],
                   "metadata": {"sc_origin": "ha_assist"}}
        headers = {"Authorization": "Bearer " + cfg.token}
        try:
            upstream = await http.post(f"http://{cfg.core}/v1/chat/completions", json=payload, headers=headers)
        except aiohttp.ClientError as exc:
            log.warning("sc-core unreachable: %s", exc)
            return web.json_response({"error": "Cortana's core (sc-core) isn't answering."}, status=502)
        if upstream.status != 200:
            detail = (await upstream.text())[:300]
            upstream.release()
            log.warning("sc-core HTTP %s: %s", upstream.status, detail)
            return web.json_response({"error": f"sc-core HTTP {upstream.status}: {detail}"}, status=502)
        turn_id = upstream.headers.get("X-SC-Turn-Id", "")

        async def deltas():
            buffer = b""
            async for chunk in upstream.content.iter_any():
                buffer += chunk
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    line = line.strip()
                    if not line.startswith(b"data:"):
                        continue
                    data = line[5:].strip()
                    if data == b"[DONE]":
                        return
                    try:
                        event = json.loads(data)
                    except ValueError:
                        continue
                    if "error" in event:
                        msg = event["error"].get("message") if isinstance(event["error"], dict) else event["error"]
                        raise RuntimeError(str(msg))
                    for ch in event.get("choices") or []:
                        piece = (ch.get("delta") or {}).get("content")
                        if piece:
                            yield piece

        def frame(content: str, done: bool, reason: str | None = None) -> dict:
            out = {"model": model, "created_at": _now(), "message": {"role": "assistant", "content": content},
                   "done": done}
            if done:
                took = int((time.monotonic() - started) * 1e9)
                out |= {"done_reason": reason or "stop", "total_duration": took, "load_duration": 0,
                        "prompt_eval_count": 0, "prompt_eval_duration": 0, "eval_count": 0, "eval_duration": took}
            return out

        if not stream:
            parts: list[str] = []
            try:
                async for piece in deltas():
                    parts.append(piece)
            except RuntimeError as exc:
                return web.json_response({"error": str(exc)}, status=502)
            finally:
                upstream.release()
            log.info("turn %s (not streamed): %.2f s", turn_id, time.monotonic() - started)
            return web.json_response(frame("".join(parts), True))

        resp = web.StreamResponse(headers={"Content-Type": "application/x-ndjson", "Cache-Control": "no-store"})
        await resp.prepare(request)
        first = None
        reason = "stop"
        try:
            async for piece in deltas():
                if first is None:
                    first = time.monotonic() - started
                await resp.write(json.dumps(frame(piece, False), ensure_ascii=False).encode() + b"\n")
        except RuntimeError as exc:
            reason = "error"
            log.warning("turn %s ended with an error: %s", turn_id, exc)
            await resp.write(json.dumps({"error": str(exc)}).encode() + b"\n")
        except (ConnectionResetError, asyncio.CancelledError):
            # Home Assistant went away (the person interrupted): closing the upstream stream
            # cancels the turn in sc-core.
            log.info("turn %s: Home Assistant closed the stream", turn_id)
            raise
        finally:
            upstream.close()
        await resp.write(json.dumps(frame("", True, reason)).encode() + b"\n")
        await resp.write_eof()
        log.info("turn %s: first words %.2f s, done %.2f s", turn_id, first or -1, time.monotonic() - started)
        return resp

    app.router.add_get("/", root)
    app.router.add_get("/api/version", version)
    app.router.add_get("/api/tags", tags)
    app.router.add_get("/api/ps", ps)
    app.router.add_post("/api/show", show)
    app.router.add_post("/api/pull", pull)
    app.router.add_post("/api/chat", chat)
    return app


def config_from_env(env: dict[str, str]) -> Config:
    tokens = Path(env.get("SC_AGENT_TOKENS", "/etc/sc/tokens"))
    user = env.get("SC_AGENT_USER", "jack")
    allow = env.get("SC_AGENT_ALLOW", "192.168.1.143,127.0.0.1,::1")
    return Config(token=load_token(tokens, user), core=env.get("SC_AGENT_CORE", "127.0.0.1:8770"),
                  model=env.get("SC_AGENT_MODEL", "cortana"),
                  allow=frozenset(a.strip() for a in allow.split(",") if a.strip()),
                  host=env.get("SC_AGENT_HOST", "0.0.0.0"), port=int(env.get("SC_AGENT_PORT", "11434")))


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    try:
        cfg = config_from_env(dict(os.environ))
    except (OSError, LookupError) as exc:
        log.error("can't start: %s", exc)
        sys.exit(78)  # EX_CONFIG: systemd won't restart-loop on it
    log.info("Ollama-compatible agent on %s:%d for Home Assistant (%s), sc-core at %s",
             cfg.host, cfg.port, ",".join(sorted(cfg.allow)), cfg.core)
    web.run_app(make_app(cfg), host=cfg.host, port=cfg.port, access_log=None, print=None)


if __name__ == "__main__":
    main()
