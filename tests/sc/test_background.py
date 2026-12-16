"""Background turns (sc-feed): lowest priority, pre-empted by people, retried."""

from __future__ import annotations

import asyncio
from dataclasses import replace

import httpx
import pytest

from sc.api import create_app
from sc.auth import parse_tokens
from sc.brain import Brain
from sc.config import Settings, load_settings
from sc.llm import LLMClient
from sc.memory import MemoryStore
from sc.turns import Limits, Turn, TurnEngine, TurnPreempted, TurnRejected

MSGS = [{"role": "user", "content": "write a post"}]


def engine_for(url: str, *, bq: float = 5.0, retries: int = 4) -> TurnEngine:
    lim = Limits(queue_s=3.0, first_token_s=2.0, total_s=5.0, max_tokens=64)
    voice = Limits(queue_s=0.5, first_token_s=2.0, total_s=5.0, max_tokens=64)
    bg = Limits(queue_s=bq, first_token_s=2.0, total_s=5.0, max_tokens=64)
    return TurnEngine(LLMClient(url, "fake"), {"voice": voice, "chat": lim, "background": bg},
                      temperature=0.5, background_retries=retries)


async def wait_running(turn: Turn, timeout: float = 2.0) -> None:
    end = asyncio.get_running_loop().time() + timeout
    while turn.status != "running":
        assert asyncio.get_running_loop().time() < end, f"turn stuck in {turn.status}"
        await asyncio.sleep(0.01)


async def test_background_completes_and_passes_extra(fake_llm):
    eng = engine_for(fake_llm.url)
    turn = Turn(kind="background", user="feed")
    text = await eng.complete(turn, MSGS, max_tokens=999, temperature=0.2,
                              extra={"response_format": {"type": "json_object"}, "stream": False})
    assert text == "Hello there."
    assert turn.status == "completed"
    req = fake_llm.requests[0]
    assert req["response_format"] == {"type": "json_object"}
    assert req["stream"] is True            # extra can't override client-owned fields
    assert req["chat_template_kwargs"] == {"enable_thinking": False}   # reasoning models answer directly
    assert req["max_tokens"] == 64          # capped at the background limit
    assert req["temperature"] == 0.2
    await eng.llm.close()


async def test_run_refuses_background_but_complete_serves_any_kind(fake_llm):
    eng = engine_for(fake_llm.url)
    with pytest.raises(ValueError):
        async for _ in eng.run(Turn(kind="background", user="feed"), MSGS):
            pass
    # The tool loop plans a voice or chat turn with complete(); it runs at that turn's priority.
    turn = Turn(kind="chat", user="agent:jack")
    assert await eng.complete(turn, MSGS) == "Hello there."
    assert turn.status == "completed"
    await eng.llm.close()


@pytest.mark.parametrize("kind", ["chat", "voice"])
async def test_person_preempts_background_which_then_retries(fake_llm, kind):
    fake_llm.script.token_delay = 0.15
    fake_llm.script.tokens = ["a", "b", "c", "d", "e"]
    eng = engine_for(fake_llm.url)
    bg = Turn(kind="background", user="feed")
    job = asyncio.create_task(eng.complete(bg, MSGS))
    await wait_running(bg)
    await asyncio.sleep(0.2)                 # background has produced some text
    person = Turn(kind=kind, user="jack")
    got = [t async for t in eng.run(person, MSGS)]
    assert got == ["a", "b", "c", "d", "e"]
    assert person.status == "completed"
    assert await job == "abcde"              # retried from scratch, partial text discarded
    assert bg.status == "completed"
    assert fake_llm.max_active == 1
    assert len(fake_llm.requests) == 3       # bg, person, bg again
    await eng.llm.close()


async def test_background_waits_behind_people_in_queue(fake_llm):
    fake_llm.script.token_delay = 0.05
    eng = engine_for(fake_llm.url)
    chat = Turn(kind="chat", user="jack")

    async def run_chat():
        return [t async for t in eng.run(chat, MSGS)]

    chat_job = asyncio.create_task(run_chat())
    await wait_running(chat)
    bg = Turn(kind="background", user="feed")
    bg_job = asyncio.create_task(eng.complete(bg, MSGS))
    await asyncio.sleep(0.05)
    assert bg.status == "queued" and chat.status == "running"   # no pre-emption upward
    await chat_job
    assert await bg_job == "Hello there."
    await eng.llm.close()


async def test_background_gives_up_after_retries(fake_llm):
    fake_llm.script.token_delay = 0.2
    eng = engine_for(fake_llm.url, retries=1)
    bg = Turn(kind="background", user="feed")
    job = asyncio.create_task(eng.complete(bg, MSGS))
    for _ in range(2):
        await wait_running(bg)
        person = Turn(kind="voice", user="jack")
        [t async for t in eng.run(person, MSGS)]
    with pytest.raises(TurnPreempted):
        await job
    assert bg.status == "cancelled"
    await eng.llm.close()


async def test_background_queue_deadline(fake_llm):
    fake_llm.script.token_delay = 0.3
    eng = engine_for(fake_llm.url, bq=0.3)
    chat = Turn(kind="chat", user="jack")

    async def run_chat():
        return [t async for t in eng.run(chat, MSGS)]

    chat_job = asyncio.create_task(run_chat())
    await wait_running(chat)
    bg = Turn(kind="background", user="feed")
    with pytest.raises(TurnRejected):
        await eng.complete(bg, MSGS)
    assert bg.status == "rejected"
    await chat_job
    await eng.llm.close()


# ── settings and tokens ─────────────────────────────────────────────────

def test_background_settings_validate(tmp_path):
    cfg = tmp_path / "sc.toml"
    cfg.write_text("background_queue_s = 0\n")
    with pytest.raises(ValueError, match="background_queue_s"):
        load_settings(env={"SC_CONFIG": str(cfg)})
    cfg.write_text("background_retries = -1\n")
    with pytest.raises(ValueError, match="background_retries"):
        load_settings(env={"SC_CONFIG": str(cfg)})
    cfg.write_text("background_max_tokens = 200\n")
    assert load_settings(env={"SC_CONFIG": str(cfg)}).background_max_tokens == 200


def test_background_token_is_a_service_not_a_person():
    tok = "f" * 40
    store = parse_tokens(f"jack chat {'j' * 40}\nvoice chat+speaker {'v' * 40}\nfeed background {tok}\n")
    assert store.users == frozenset({"jack"})
    assert store.match(tok).can("background")


# ── HTTP endpoint ───────────────────────────────────────────────────────

@pytest.fixture
def bg_client(tmp_path, encoder):
    made = []

    def _make(llm_url: str):
        raw = {"jack": "j" * 43, "feed": "f" * 43}
        tokens = parse_tokens(f"jack chat {raw['jack']}\nfeed background {raw['feed']}\n")
        settings = replace(Settings(), db_path=tmp_path / "sc.db")
        store = MemoryStore(settings.db_path, encoder)
        brain = Brain(settings, store, LLMClient(llm_url, "fake"))
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(settings, brain, tokens)),
                                   base_url="http://sc")
        made.append(store)
        return client, brain, raw

    yield _make
    for store in made:
        store.close()


def auth(token):
    return {"Authorization": f"Bearer {token}"}


async def test_background_endpoint(bg_client, fake_llm):
    c, brain, raw = bg_client(fake_llm.url)
    body = {"messages": [{"role": "system", "content": "be terse"}, {"role": "user", "content": "go"}],
            "max_tokens": 40, "temperature": 0.1,
            "json_schema": {"type": "object", "properties": {"post": {"type": "string"}}}}
    r = await c.post("/v1/background/completions", json=body, headers=auth(raw["feed"]))
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["text"] == "Hello there." and out["turn_id"].startswith("t-") and out["tokens"] == 3
    sent = fake_llm.requests[-1]
    assert sent["messages"][0] == {"role": "system", "content": "be terse"}   # no persona injected
    assert sent["response_format"]["json_schema"]["schema"]["properties"]["post"] == {"type": "string"}
    assert brain.store.stats()["messages"] == 0                              # nothing logged
    await c.aclose()


async def test_background_endpoint_scopes_and_validation(bg_client, fake_llm):
    c, _, raw = bg_client(fake_llm.url)
    ok = {"messages": [{"role": "user", "content": "go"}]}
    r = await c.post("/v1/background/completions", json=ok, headers=auth(raw["jack"]))
    assert r.status_code == 403 and r.json()["error"]["code"] == "background_scope_required"
    r = await c.post("/v1/chat/completions", json=ok, headers=auth(raw["feed"]))
    assert r.status_code == 403                                            # service can't chat
    assert (await c.post("/v1/background/completions", json=ok)).status_code == 401
    bad = [
        {"messages": [{"role": "assistant", "content": "x"}]},
        {"messages": [{"role": "tool", "content": "x"}]},
        {"messages": [{"role": "user", "content": "x"}], "max_tokens": 0},
        {"messages": [{"role": "user", "content": "x"}], "surprise": 1},
        {"messages": []},
    ]
    for b in bad:
        r = await c.post("/v1/background/completions", json=b, headers=auth(raw["feed"]))
        assert r.status_code == 400, (b, r.text)
    await c.aclose()


async def test_background_endpoint_model_down(bg_client):
    c, _, raw = bg_client("http://127.0.0.1:9")
    r = await c.post("/v1/background/completions", json={"messages": [{"role": "user", "content": "go"}]},
                     headers=auth(raw["feed"]))
    assert r.status_code == 503 and r.json()["error"]["code"] == "llm_unavailable"
    await c.aclose()
