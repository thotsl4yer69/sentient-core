"""sc-feed against a real llama-server (skipped without one; see conftest
``real_llm_url``): grammar-constrained JSON through sc-core's background lane,
grounding on real model output, and a chat turn pre-empting a feed post."""

from __future__ import annotations

import asyncio
import json
import os
import time
from dataclasses import replace

import httpx
import pytest

from sc.api import create_app
from sc.auth import parse_tokens
from sc.brain import Brain
from sc.config import Settings
from sc.feed.config import Account
from sc.feed.store import ItemRow
from sc.feed.writer import POST_SCHEMA, Writer, build_messages, ungrounded
from sc.llm import LLMClient
from sc.memory import MemoryStore

FEED, JACK = "f" * 43, "j" * 43

STORIES = [
    [ItemRow(1, "https://a.example/1", "Google DeepMind releases Gemma 4 open-weight models",
             "Google DeepMind released Gemma 4, a family of open-weight models in E2B, E4B and 27B sizes, "
             "built for phones and laptops. The company says the 27B model scores 12.5% higher on MMLU than "
             "Gemma 3, based on its own testing.", "", "", "DeepMind blog", "lab_wire", 1.0, 1),
     ItemRow(2, "https://b.example/2", "Gemma 4 is out with open weights for on-device use",
             "The new models run locally and ship under an open licence. Independent benchmarks are not yet "
             "available.", "", "", "Hugging Face blog", "model_release", 2.0, 1)],
    [ItemRow(3, "https://c.example/3", "Earthquake of magnitude 7.1 strikes off the coast of Japan",
             "A magnitude 7.1 earthquake struck off Japan's northeast coast on Tuesday, the Japan "
             "Meteorological Agency said, and a tsunami advisory was issued for the Miyagi coast.", "", "",
             "ABC Top Stories", "world_wire", 3.0, 2)],
    [ItemRow(4, "https://d.example/4", "Show HN: I wrote a SQLite clone in Zig",
             "A single-file database engine written in Zig that passes 80% of the SQLite test suite.",
             "210 points · 77 comments on HN", "", "Hacker News", "hn_frontpage", 4.0, 3)],
]


class LocalCore:
    """CoreClient-compatible adapter: same HTTP API, in-process transport."""

    def __init__(self, client: httpx.AsyncClient):
        self.client = client
        self.enabled = True

    async def complete(self, messages, *, schema, max_tokens, temperature):
        r = await self.client.post("/v1/background/completions", headers={"Authorization": f"Bearer {FEED}"},
                                   json={"messages": messages, "json_schema": schema, "max_tokens": max_tokens,
                                         "temperature": temperature}, timeout=600)
        if r.status_code != 200:
            return None, f"http_{r.status_code}"
        return r.json()["text"], "ok"


@pytest.fixture
def core(tmp_path, encoder, real_llm_url):
    tokens = parse_tokens(f"jack chat {JACK}\nfeed background {FEED}\n")
    slow = float(os.environ.get("SC_TEST_SLOW_FACTOR", "1"))
    settings = replace(Settings(), db_path=tmp_path / "sc.db", chat_first_token_s=120 * slow,
                       chat_total_s=300 * slow, background_first_token_s=300 * slow, background_total_s=600 * slow)
    store = MemoryStore(settings.db_path, encoder)
    brain = Brain(settings, store, LLMClient(real_llm_url, "real"))
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(settings, brain, tokens)),
                               base_url="http://sc", timeout=900)
    yield client, brain
    store.close()


async def test_real_model_writes_grounded_json_posts(core):
    client, brain = core
    writer = Writer(LocalCore(client), temperature=0.3)
    results = []
    for items in STORIES:
        msgs = build_messages(Account(items[0].account, items[0].account), items, previous=None,
                              n_sources=len({i.source for i in items}))
        raw, status = await writer.core.complete(msgs, schema=POST_SCHEMA, max_tokens=220, temperature=0.3)
        assert status == "ok", status
        data = json.loads(raw)                                   # the grammar guarantees valid JSON
        assert set(data) == {"post", "skeptic"} and isinstance(data["post"], str)
        written = await writer.write(Account(items[0].account, items[0].account), items, previous=None,
                                     n_sources=len({i.source for i in items}))
        src = "\n".join(f"{i.source} {i.title} {i.summary} {i.extra}" for i in items)
        if written.via == "llm":
            assert ungrounded(written.text, src) == [] and len(written.text) <= 280
        else:
            assert written.text == max(items, key=lambda i: i.published).title
        results.append(written)
        print(f"\n[{written.via}] {written.text}\n   skeptic: {written.skeptic!r} {written.reason}")
    assert sum(w.via == "llm" for w in results) >= 1, "the model never produced a grounded post"
    await brain.llm.close()


async def test_real_model_chat_preempts_feed_post(core):
    client, brain = core
    items = STORIES[0]
    msgs = build_messages(Account("lab_wire", "Lab Wire"), items, previous=None, n_sources=2)
    bg = asyncio.create_task(client.post(
        "/v1/background/completions", headers={"Authorization": f"Bearer {FEED}"},
        json={"messages": msgs, "json_schema": POST_SCHEMA, "max_tokens": 200}))
    for _ in range(600):
        active = brain.engine.active
        if active is not None and active.kind == "background" and active.stats.first_token_at:
            break
        await asyncio.sleep(0.05)
    else:
        pytest.fail("background turn never started generating")
    t0 = time.monotonic()
    chat = await client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {JACK}"},
                             json={"messages": [{"role": "user", "content": "Say hi in three words."}]})
    chat_s = time.monotonic() - t0
    assert chat.status_code == 200 and chat.json()["choices"][0]["message"]["content"].strip()
    r = await bg
    assert r.status_code == 200, r.text
    assert json.loads(r.json()["text"])["post"]                  # retried after the chat turn, still valid
    print(f"\nchat answered in {chat_s:.1f}s while a feed post was mid-generation")
    await brain.llm.close()
