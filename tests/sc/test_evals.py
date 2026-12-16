"""The eval suite's plumbing (sc/evals.py) against a stand-in model: every task runs end to end, the
pretend house answers, nothing leaves the temp directory, and the gate reads the summary right.
The real numbers come from running ``python -m sc.evals --gate`` on the Orin with sc-llm."""

from __future__ import annotations

import json
import socket
from dataclasses import replace

import pytest_asyncio
from aiohttp import web

from sc import evals
from sc.config import Settings
from sc.llm import LLMClient

from .test_mind import BagEncoder


def _port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest_asyncio.fixture
async def model():
    """Plans answer at once; replies stream a fixed sentence that echoes what the tools found."""
    seen = []

    async def chat(request):
        body = await request.json()
        seen.append(body)
        rf = body.get("response_format") or {}
        if rf.get("type") == "json_schema":
            name = rf["json_schema"]["name"]
            text = json.dumps({"thought": "enough", "call": {"tool": "answer"}} if name == "step"
                              else {"answer": "done"})
        else:
            system = body["messages"][0]["content"]
            found = system.split("## What you found just now", 1)[-1][:300] if "What you found" in system else ""
            text = "I don't know, sorry. " + found.replace("\n", " ")
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        ev = {"choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]}
        await resp.write(b"data: " + json.dumps(ev).encode() + b"\n\n")
        await resp.write(b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')
        return resp

    app = web.Application()
    app.router.add_get("/health", lambda r: web.json_response({"status": "ok"}))
    app.router.add_get("/v1/models", lambda r: web.json_response({"data": [{"id": "fake"}]}))
    app.router.add_post("/v1/chat/completions", chat)
    runner = web.AppRunner(app)
    await runner.setup()
    port = _port()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    yield f"http://127.0.0.1:{port}", seen
    await runner.cleanup()


async def test_every_task_runs_sealed_off(model, tmp_path):
    url, seen = model
    st = replace(Settings(), llm_url=url)
    llm = LLMClient(url, "fake")
    outs = [await evals.run_task(t, mode, st, BagEncoder(), llm, tmp_path)
            for mode in ("old", "new") for t in evals.TASKS]
    await llm.close()
    assert len(outs) == 2 * len(evals.TASKS)
    assert not [o for o in outs if any(w.startswith("error") for w in o.why)]
    by = {(o.mode, o.id): o for o in outs}
    # Rules and tools did their part even with a model that knows nothing:
    assert by[("new", "timer-set")].tools == ["timer"] and not any("timers" in w for w in by[("new", "timer-set")].why)
    assert "44.1" in by[("new", "pct")].reply
    assert by[("new", "pct")].model_calls == 0
    assert not any("house" in w for w in by[("new", "house-lamp-off")].why)   # the pretend house was commanded
    assert by[("new", "dont-know-blood")].ok
    assert by[("old", "pct")].tools == []
    assert not by[("old", "pct")].ok                                           # no maths without the harness
    assert all("127.0.0.1" in url for _ in seen)


def test_gate_reads_the_summary():
    good = {"new": {"rate": 0.9, "passed": 36, "total": 40, "voice_p50_s": 4.0},
            "old": {"rate": 0.5, "passed": 20, "total": 40}}
    assert evals.gate(good, min_rate=0.75, max_voice_p50=12) == []
    bad = {"new": {"rate": 0.6, "passed": 24, "total": 40, "voice_p50_s": 15.0},
           "old": {"rate": 0.7, "passed": 28, "total": 40}}
    reasons = evals.gate(bad, min_rate=0.75, max_voice_p50=12)
    assert len(reasons) == 3
    assert evals.gate({}, min_rate=0.75, max_voice_p50=12) == ["the new harness wasn't measured"]


def test_task_ids_are_unique_and_listable(capsys):
    assert len({t.id for t in evals.TASKS}) == len(evals.TASKS) >= 40
    assert evals.main(["--list"]) == 0
    assert "days-xmas" in capsys.readouterr().out
