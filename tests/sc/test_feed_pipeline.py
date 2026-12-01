"""sc-feed end to end: real HTTP sources (local), real sc-core API with the
background lane, a scripted model server, MiniLM clustering, grounding,
conditional GET, back-off, updates, breaking + ntfy, pruning."""

from __future__ import annotations

import asyncio
import json
import socket
from dataclasses import dataclass, field, replace
from email.utils import formatdate

import pytest_asyncio
import uvicorn
from aiohttp import web

from sc.api import create_app as create_core_app
from sc.auth import parse_tokens
from sc.brain import Brain
from sc.config import Settings
from sc.feed.config import FeedSettings, Source
from sc.feed.notify import Notifier
from sc.feed.pipeline import Pipeline
from sc.feed.sources import Fetcher
from sc.feed.store import FeedStore
from sc.feed.writer import CoreClient, Writer
from sc.llm import LLMClient
from sc.memory import MemoryStore

T = 1_796_000_000.0          # fixed "now" (Dec 2026)
FEED_TOKEN = "f" * 43
GEMMA_JSON = json.dumps({"post": "Google DeepMind released Gemma 4 with open weights for on-device use.",
                         "skeptic": "Only one outlet so far reports it."})


def _port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def rss(*items: tuple[str, str, float]) -> bytes:
    body = "".join(
        f"<item><title>{t}</title><link>{u}</link><description>{t} — full report.</description>"
        f"<pubDate>{formatdate(ts)}</pubDate></item>" for t, u, ts in items)
    return f'<?xml version="1.0"?><rss version="2.0"><channel><title>x</title>{body}</channel></rss>'.encode()


def atom(*items: tuple[str, str, float]) -> bytes:
    from datetime import datetime, timezone
    body = "".join(
        f'<entry><title>{t}</title><link href="{u}"/><summary>{t}.</summary>'
        f"<updated>{datetime.fromtimestamp(ts, timezone.utc).isoformat()}</updated></entry>" for t, u, ts in items)
    return f'<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">{body}</feed>'.encode()


@dataclass
class Sources:
    url: str = ""
    docs: dict[str, dict] = field(default_factory=dict)
    hits: dict[str, int] = field(default_factory=dict)
    conditional: dict[str, int] = field(default_factory=dict)
    ntfy: list[tuple[dict, str]] = field(default_factory=list)

    def put(self, path: str, body: bytes, *, etag: str | None = None, status: int = 200,
            ctype: str = "application/xml") -> None:
        self.docs[path] = {"body": body, "etag": etag, "status": status, "ctype": ctype}


@pytest_asyncio.fixture
async def sources():
    state = Sources()

    async def doc(request: web.Request):
        path = request.path
        state.hits[path] = state.hits.get(path, 0) + 1
        d = state.docs.get(path)
        if d is None:
            return web.Response(status=404)
        if d["etag"] and request.headers.get("If-None-Match") == d["etag"]:
            state.conditional[path] = state.conditional.get(path, 0) + 1
            return web.Response(status=304, headers={"ETag": d["etag"]})
        headers = {"ETag": d["etag"]} if d["etag"] else {}
        return web.Response(body=d["body"], status=d["status"], content_type=d["ctype"], headers=headers)

    async def ntfy(request: web.Request):
        state.ntfy.append((dict(request.headers), (await request.read()).decode()))
        return web.json_response({"id": "x"})

    app = web.Application()
    app.router.add_post("/ntfy/feed", ntfy)
    app.router.add_get("/{tail:.*}", doc)
    runner = web.AppRunner(app, shutdown_timeout=1)
    await runner.setup()
    port = _port()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    state.url = f"http://127.0.0.1:{port}"
    try:
        yield state
    finally:
        await runner.cleanup()


@pytest_asyncio.fixture
async def core(tmp_path, encoder, fake_llm):
    """The real sc-core HTTP API on a loopback port, model = scripted server."""
    tokens = parse_tokens(f"jack chat {'j' * 43}\nfeed background {FEED_TOKEN}\n")
    settings = replace(Settings(), db_path=tmp_path / "sc.db")
    store = MemoryStore(settings.db_path, encoder)
    brain = Brain(settings, store, LLMClient(fake_llm.url, "fake"))
    port = _port()
    server = uvicorn.Server(uvicorn.Config(create_core_app(settings, brain, tokens), host="127.0.0.1", port=port,
                                           log_level="warning", lifespan="off"))
    task = asyncio.create_task(server.serve())
    for _ in range(200):
        if server.started:
            break
        await asyncio.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await task
        await brain.llm.close()
        store.close()


def feed_settings(tmp_path, src_url: str, **over) -> FeedSettings:
    sources = (
        Source("Outlet A", "rss", "wire_a", url=f"{src_url}/a.xml"),
        Source("Outlet B", "rss", "wire_b", url=f"{src_url}/b.atom"),
        Source("Outlet C", "rss", "wire_c", url=f"{src_url}/c.xml"),
        Source("Outlet D", "rss", "wire_d", url=f"{src_url}/d.xml"),
        Source("HN", "hn", "hn_frontpage", url=f"{src_url}/hn.json", weight=0.8),
        Source("Broken", "rss", "broken", url=f"{src_url}/broken.xml"),
        Source("Evil", "rss", "evil", url=f"{src_url}/evil.xml"),
    )
    base = FeedSettings(db_path=tmp_path / "feed.db", cycle_s=900, sources=sources, ntfy_url=f"{src_url}/ntfy/feed",
                        breaking_sources=4, update_new_sources=2, max_posts_per_cycle=12)
    return replace(base, **over)


def make_pipeline(settings: FeedSettings, encoder, core_url: str | None, clock):
    store = FeedStore(settings.db_path)
    client = CoreClient(core_url, FEED_TOKEN if core_url else None, timeout_s=30) if core_url else None
    fetcher = Fetcher(settings)
    pipe = Pipeline(settings, store, encoder, fetcher, Writer(client), Notifier(settings.ntfy_url), clock=clock)
    return pipe, store, fetcher, client


def cycle1_docs(src: Sources) -> None:
    src.put("/a.xml", rss(
        ("Google DeepMind releases Gemma 4 open-weight models", "https://a.example/gemma4", T - 3600),
        ("Earthquake of magnitude 7.1 strikes off the coast of Japan", "https://a.example/quake", T - 7200),
        ("Ancient story nobody wants", "https://a.example/old", T - 100 * 3600),
    ), etag='"a1"')
    src.put("/b.atom", atom(
        ("DeepMind's Gemma 4 family is out with open weights for on-device use", "https://b.example/g4", T - 1800),
        ("Japan hit by powerful 7.1 quake, tsunami warning issued", "https://b.example/jpq", T - 3000),
    ), ctype="application/atom+xml")
    src.put("/c.xml", rss())
    src.put("/d.xml", rss())
    src.put("/hn.json", json.dumps({"hits": [
        {"title": "Show HN: I wrote a SQLite clone in Zig", "url": "https://zig.example/sqlite", "objectID": "9",
         "points": 210, "num_comments": 77, "created_at_i": int(T - 600)}]}).encode(), ctype="application/json")
    src.put("/broken.xml", b"oops", status=500)
    src.put("/evil.xml", b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "a">]><rss><channel/></rss>')


async def test_full_cycle_against_real_core(tmp_path, encoder, fake_llm, sources, core):
    fake_llm.script.tokens = [GEMMA_JSON[i:i + 9] for i in range(0, len(GEMMA_JSON), 9)]
    cycle1_docs(sources)
    now = [T]
    settings = feed_settings(tmp_path, sources.url)
    pipe, store, fetcher, client = make_pipeline(settings, encoder, core, lambda: now[0])
    try:
        s1 = await pipe.cycle()
        assert s1.sources_due == 7 and s1.fetched_ok == 5
        assert set(s1.errors) == {"Broken", "Evil"} and "HTTP 500" in s1.errors["Broken"]
        assert "entities" in s1.errors["Evil"]
        assert s1.new_items == 5                       # the 100h-old item was skipped
        assert s1.new_stories == 3                     # gemma (A+B), quake (A+B), HN
        assert s1.posts_llm == 1 and s1.posts_title == 2
        assert s1.llm_fallbacks == {"ungrounded": 2}   # the model's Gemma text doesn't fit the others

        # every model call went through sc-core's background lane with a JSON schema
        assert len(fake_llm.requests) == 3
        req = fake_llm.requests[0]
        assert req["response_format"]["type"] == "json_schema"
        assert req["response_format"]["json_schema"]["schema"]["required"] == ["post", "skeptic"]
        assert "SOURCES:" in req["messages"][1]["content"]

        posts = store.posts_between(0, float("inf"), 50)
        by_via = {p["via"]: p for p in posts}
        gemma = by_via["llm"]
        assert gemma["text"].startswith("Google DeepMind released Gemma 4")
        assert gemma["skeptic"] == "Only one outlet so far reports it."
        assert gemma["story_sources"] == 2 and gemma["ts"] == T - 1800    # newest source item time
        titles = sorted(p["text"] for p in posts if p["via"] == "title")
        assert titles == ["Japan hit by powerful 7.1 quake, tsunami warning issued",
                          "Show HN: I wrote a SQLite clone in Zig"]
        assert sources.ntfy == []

        # ── cycle 2, five minutes later: two more outlets pile onto the quake ──
        now[0] = T + 300
        sources.put("/c.xml", rss(("Tsunami warning after 7.1 earthquake near Japan", "https://c.example/t", T + 100)))
        sources.put("/d.xml", rss(("Japan earthquake: 7.1 magnitude quake triggers tsunami alert",
                                   "https://d.example/q", T + 200)))
        s2 = await pipe.cycle()
        assert sources.conditional.get("/a.xml") == 1 and s2.not_modified == 1   # ETag honoured
        assert s2.sources_due == 5                     # Broken and Evil are backing off
        assert s2.new_items == 2 and s2.new_stories == 0
        assert s2.updates == 1 and s2.breaking == 1
        quake_posts = [p for p in store.posts_between(0, float("inf"), 50) if "quake" in p["text"].lower()
                       or "earthquake" in p["text"].lower()]
        assert [p["kind"] for p in quake_posts] == ["update", "post"]
        assert quake_posts[0]["story_sources"] == 4 and quake_posts[0]["breaking_at"] == T + 300
        assert len(sources.ntfy) == 1
        headers, body = sources.ntfy[0]
        assert "4 sources" in headers["Title"] and headers["Click"].startswith("https://")
        assert "earthquake" in body.lower() or "quake" in body.lower()

        # ── cycle 3: nothing new → nothing written, breaking not re-sent ──
        now[0] = T + 1200
        s3 = await pipe.cycle()
        assert s3.new_items == 0 and s3.posts_llm == s3.posts_title == 0 and len(sources.ntfy) == 1

        state = {r["name"]: r for r in store.all_source_states()}
        assert state["Broken"]["fails"] == 2 and state["Outlet A"]["fails"] == 0
        assert state["Outlet A"]["etag"] == '"a1"'

        # ── retention: everything is pruned once old, except a bookmarked story ──
        store.react("jack", gemma["id"], "bookmark", True, T)
        now[0] = T + 31 * 86400
        s4 = await pipe.cycle()
        assert s4.pruned_stories == 2
        left = store.posts_between(0, float("inf"), 50)
        assert [p["id"] for p in left] == [gemma["id"]]
        assert store.check()
    finally:
        await fetcher.close()
        await client.close()
        store.close()


async def test_without_model_lane_posts_headlines_and_backlog_rules(tmp_path, encoder, sources):
    cycle1_docs(sources)
    settings = feed_settings(tmp_path, sources.url, write_with_llm=False)
    pipe, store, fetcher, _ = make_pipeline(settings, encoder, None, lambda: T)
    try:
        s = await pipe.cycle()
        assert s.posts_llm == 0 and s.posts_title == 3
        assert all(p["via"] == "title" for p in store.posts_between(0, float("inf"), 50))
    finally:
        await fetcher.close()
        store.close()


async def test_model_budget_leaves_fresh_stories_waiting(tmp_path, encoder, fake_llm, sources, core):
    """One model post per cycle: the top story gets it, fresh ones wait for the next
    cycle, and anything older than title_backlog_after_h gets its headline now."""
    fake_llm.script.tokens = [GEMMA_JSON]
    sources.put("/a.xml", rss(
        ("Google DeepMind releases Gemma 4 open-weight models", "https://a.example/gemma4", T - 600),
        ("Council approves new bike lanes for Bendigo", "https://a.example/bike", T - 1200),
        ("Old but unposted: rover finds ice", "https://a.example/ice", T - 5 * 3600),
    ))
    for p in ("/b.atom", "/c.xml", "/d.xml"):
        sources.put(p, rss())
    sources.put("/hn.json", b'{"hits": []}', ctype="application/json")
    sources.put("/broken.xml", rss())
    sources.put("/evil.xml", rss())
    settings = feed_settings(tmp_path, sources.url, max_posts_per_cycle=1)
    pipe, store, fetcher, client = make_pipeline(settings, encoder, core, lambda: T)
    try:
        s = await pipe.cycle()
        assert s.posts_llm + s.posts_title == 2            # top story via model attempt + old one as headline
        texts = {p["text"] for p in store.posts_between(0, float("inf"), 50)}
        assert "Old but unposted: rover finds ice" in texts
        assert not any("bike" in t.lower() for t in texts)  # fresh, waiting for the model
        assert len(store.stories_to_write(0, 2)) == 1
    finally:
        await fetcher.close()
        await client.close()
        store.close()


async def test_model_down_falls_back_to_headline(tmp_path, encoder, sources):
    cycle1_docs(sources)
    settings = feed_settings(tmp_path, sources.url)
    store = FeedStore(settings.db_path)
    client = CoreClient("http://127.0.0.1:9", FEED_TOKEN, timeout_s=5)
    fetcher = Fetcher(settings)
    pipe = Pipeline(settings, store, encoder, fetcher, Writer(client), Notifier(""), clock=lambda: T)
    try:
        s = await pipe.cycle()
        assert s.posts_title == 3 and s.posts_llm == 0
        assert s.llm_fallbacks == {"unreachable": 3}
    finally:
        await fetcher.close()
        await client.close()
        store.close()


async def test_backlog_on_first_fetch_is_not_breaking(tmp_path, encoder, sources):
    """Four outlets covering a two-day-old quake, all ingested in one first cycle:
    widely covered, but not breaking, and no push."""
    old = T - 48 * 3600
    sources.put("/a.xml", rss(("Earthquake of magnitude 7.1 strikes off the coast of Japan", "https://a.example/q", old)))
    sources.put("/b.atom", atom(("Japan hit by powerful 7.1 quake, tsunami warning issued", "https://b.example/q",
                                 old + 600)))
    sources.put("/c.xml", rss(("Tsunami warning after 7.1 earthquake near Japan", "https://c.example/q", old + 900)))
    sources.put("/d.xml", rss(("Japan earthquake: 7.1 magnitude quake triggers tsunami alert", "https://d.example/q",
                               old + 1200)))
    sources.put("/hn.json", b'{"hits": []}', ctype="application/json")
    sources.put("/broken.xml", rss())
    sources.put("/evil.xml", rss())
    settings = feed_settings(tmp_path, sources.url, write_with_llm=False)
    pipe, store, fetcher, _ = make_pipeline(settings, encoder, None, lambda: T)
    try:
        s = await pipe.cycle()
        assert s.new_stories == 1 and s.posts_title == 1
        assert s.breaking == 0 and sources.ntfy == []
        (post,) = store.posts_between(0, float("inf"), 10)
        assert post["story_sources"] == 4 and post["breaking_at"] is None
    finally:
        await fetcher.close()
        store.close()
