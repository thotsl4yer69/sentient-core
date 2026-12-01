"""sc-feed HTTP API and PWA shell."""

from __future__ import annotations

import asyncio

import httpx
import numpy as np
import pytest

from sc.auth import parse_tokens
from sc.feed.config import Account, FeedSettings, Source
from sc.feed.store import FeedStore
from sc.feed.web import create_app

T = 1_796_000_000.0
TOK = {"jack": "j" * 43, "partner": "p" * 43, "voice": "v" * 43, "feed": "f" * 43}


def unit(seed: int) -> np.ndarray:
    v = np.random.default_rng(seed).standard_normal(384).astype(np.float32)
    return v / np.linalg.norm(v)


@pytest.fixture
def world(tmp_path):
    settings = FeedSettings(
        db_path=tmp_path / "feed.db",
        sources=(Source("arXiv", "rss", "arxiv_drop", url="https://x/a"),
                 Source("ABC", "rss", "world_wire", url="https://x/b", weight=1.2)),
        accounts=(Account("arxiv_drop", "arXiv drop"), Account("world_wire", "World Wire")),
    )
    store = FeedStore(settings.db_path)
    tokens = parse_tokens(f"jack chat {TOK['jack']}\npartner chat {TOK['partner']}\n"
                          f"voice chat+speaker {TOK['voice']}\nfeed background {TOK['feed']}\n")
    refresh = asyncio.Event()
    app = create_app(settings, store, tokens, refresh=refresh, llm_enabled=True, clock=lambda: T)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://feed")
    yield client, store, refresh
    store.close()


def add_story(store: FeedStore, n: int, *, source="arXiv", account="arxiv_drop", ts=None, text=None, seed=None,
              published=None) -> tuple[int, int]:
    vec = unit(seed if seed is not None else n)
    item = {"url_hash": f"h{n}", "url": f"https://e.example/{n}", "title": f"Item {n}", "summary": "s",
            "source": source, "account": account, "published": published if published is not None else T - n * 60}
    item_id, story_id = store.add_item_new_story(item, vec, T)
    post_id = store.add_post(story_id=story_id, kind="post", account=account, text=text or f"Post {n}", skeptic="",
                             via="llm", item_id=item_id, n_sources=1, breaking=False,
                             ts=ts if ts is not None else item["published"], now=T)
    return story_id, post_id


def h(who: str) -> dict:
    return {"Authorization": f"Bearer {TOK[who]}"}


async def test_shell_is_public_and_locked_down(world):
    c, _, _ = world
    r = await c.get("/")
    assert r.status_code == 200 and "<template id=\"post-tpl\">" in r.text
    csp = r.headers["content-security-policy"]
    assert "script-src 'self'" in csp and "unsafe-inline" not in csp and "frame-ancestors 'none'" in csp
    assert r.headers["referrer-policy"] == "no-referrer"
    for path in ("/app.js", "/style.css", "/sw.js", "/manifest.webmanifest", "/icon.svg"):
        assert (await c.get(path)).status_code == 200, path
    assert "innerHTML" not in (await c.get("/app.js")).text      # untrusted text never parsed as HTML


async def test_auth(world):
    c, _, _ = world
    assert (await c.get("/api/feed")).status_code == 401
    assert (await c.get("/api/feed", headers={"Authorization": "Bearer " + "x" * 40})).status_code == 401
    for service in ("voice", "feed"):
        r = await c.get("/api/feed", headers=h(service))
        assert r.status_code == 403 and r.json()["error"]["code"] == "people_only"
    r = await c.get("/api/me", headers=h("jack"))
    assert r.json()["user"] == "jack" and r.json()["title"] == "1312 WIRE"
    assert r.headers["cache-control"] == "no-store"


async def test_latest_pagination_with_equal_timestamps(world):
    c, store, _ = world
    ids = [add_story(store, n, ts=T - 3600)[1] for n in range(7)]        # arXiv-style identical times
    seen, before = [], None
    for _ in range(5):
        q = {"limit": 3} | ({"before": before} if before else {})
        body = (await c.get("/api/feed", params=q, headers=h("jack"))).json()
        seen += [p["id"] for p in body["posts"]]
        before = body["next_before"]
        if before is None:
            break
    assert sorted(seen) == sorted(ids) and len(seen) == len(set(seen)) == 7
    r = await c.get("/api/feed", params={"before": "nonsense:x"}, headers=h("jack"))
    assert r.status_code == 400


async def test_reactions_are_per_person_and_shape_top(world):
    c, store, _ = world
    # Two stories similar to each other, one unrelated; equal age and coverage.
    base = unit(100)
    near = base + 0.05 * unit(101)
    near /= np.linalg.norm(near)
    _, p_liked = add_story(store, 1, seed=100, published=T - 600, ts=T - 600)
    s_near, p_near = add_story(store, 2, seed=0, published=T - 600, ts=T - 600)
    store._db.execute("UPDATE stories SET centroid=? WHERE id=?", (near.astype(np.float32).tobytes(), s_near))
    _, p_other = add_story(store, 3, seed=200, published=T - 600, ts=T - 600)

    r = await c.put(f"/api/posts/{p_liked}/like", headers=h("jack"))
    assert r.json() == {"post_id": p_liked, "like": True}
    assert (await c.put("/api/posts/999/like", headers=h("jack"))).status_code == 404
    assert (await c.put(f"/api/posts/{p_liked}/retweet", headers=h("jack"))).status_code == 404

    top = (await c.get("/api/feed", params={"mode": "top"}, headers=h("jack"))).json()["posts"]
    order = [p["id"] for p in top]
    assert order.index(p_near) < order.index(p_other)          # affinity pulls the similar story up
    assert top[order.index(p_near)]["score"]["affinity"] > 0
    assert next(p for p in top if p["id"] == p_liked)["liked"] is True

    partner = (await c.get("/api/feed", headers=h("partner"))).json()["posts"]
    assert not any(p["liked"] for p in partner)                 # jack's like is jack's

    await c.put(f"/api/posts/{p_other}/bookmark", headers=h("partner"))
    saved = (await c.get("/api/bookmarks", headers=h("partner"))).json()["posts"]
    assert [p["id"] for p in saved] == [p_other] and saved[0]["bookmarked"]
    await c.delete(f"/api/posts/{p_other}/bookmark", headers=h("partner"))
    assert (await c.get("/api/bookmarks", headers=h("partner"))).json()["posts"] == []


async def test_mutes(world):
    c, store, _ = world
    add_story(store, 1, text="Quantum gravity paper drops")
    add_story(store, 2, source="ABC", account="world_wire", text="Federal budget update")
    add_story(store, 3, text="Another arXiv paper")
    r = await c.post("/api/mutes", json={"kind": "keyword", "value": "  Quantum "}, headers=h("jack"))
    assert r.json()["muted"]["value"] == "quantum"
    texts = [p["text"] for p in (await c.get("/api/feed", headers=h("jack"))).json()["posts"]]
    assert "Quantum gravity paper drops" not in texts and len(texts) == 2
    await c.post("/api/mutes", json={"kind": "account", "value": "arxiv_drop"}, headers=h("jack"))
    texts = [p["text"] for p in (await c.get("/api/feed", headers=h("jack"))).json()["posts"]]
    assert texts == ["Federal budget update"]
    top = (await c.get("/api/feed", params={"mode": "top"}, headers=h("jack"))).json()["posts"]
    assert [p["text"] for p in top] == ["Federal budget update"]
    assert len((await c.get("/api/feed", headers=h("partner"))).json()["posts"]) == 3   # partner unaffected
    bad = await c.post("/api/mutes", json={"kind": "account", "value": "nobody"}, headers=h("jack"))
    assert bad.status_code == 400
    bad = await c.post("/api/mutes", json={"kind": "colour", "value": "red"}, headers=h("jack"))
    assert bad.status_code == 422
    await c.delete("/api/mutes", params={"kind": "account", "value": "arxiv_drop"}, headers=h("jack"))
    assert len((await c.get("/api/feed", headers=h("jack"))).json()["posts"]) == 2
    assert (await c.get("/api/mutes", headers=h("jack"))).json()["mutes"][0]["value"] == "quantum"


async def test_account_filter_story_catchup_status_refresh(world):
    c, store, refresh = world
    s1, _ = add_story(store, 1)
    add_story(store, 2, source="ABC", account="world_wire")
    only = (await c.get("/api/feed", params={"account": "world_wire"}, headers=h("jack"))).json()["posts"]
    assert [p["account"]["handle"] for p in only] == ["world_wire"] and only[0]["account"]["name"] == "World Wire"

    # an update on story 1 from a second outlet
    item2 = {"url_hash": "u2", "url": "https://abc.example/1", "title": "Item 1 from ABC", "summary": "",
             "source": "ABC", "account": "world_wire", "published": T - 30}
    iid = store.add_item_to_story(item2, unit(1), s1, unit(1), T)
    store.add_post(story_id=s1, kind="update", account="arxiv_drop", text="Update on 1", skeptic="Single lab result.",
                   via="llm", item_id=iid, n_sources=2, breaking=False, ts=T, now=T)
    st = (await c.get(f"/api/story/{s1}", headers=h("jack"))).json()
    assert [p["kind"] for p in st["posts"]] == ["post", "update"]
    assert {i["source"] for i in st["items"]} == {"arXiv", "ABC"} and st["posts"][1]["n_sources"] == 2
    assert (await c.get("/api/story/999", headers=h("jack"))).status_code == 404

    cu = (await c.get("/api/catchup", params={"since": T - 3600}, headers=h("jack"))).json()
    assert cu["total"] == 2 and cu["posts"][0]["text"] == "Update on 1"   # newest post per story only

    store.set_meta("last_cycle", {"started": T - 60, "new_items": 3, "posts_llm": 1, "posts_title": 2, "errors": {}})
    store.record_fetch("arXiv", now=T, ok=False, error="HTTP 503")
    status = (await c.get("/api/status", headers=h("jack"))).json()
    assert status["sources"][0]["last_error"] == "HTTP 503" and status["store"]["posts"] == 3
    assert (await c.get("/healthz")).json()["status"] == "ok"

    assert not refresh.is_set()
    assert (await c.post("/api/refresh", headers=h("partner"))).json() == {"refresh": True}
    assert refresh.is_set()


async def test_healthz_degraded_without_cycles(world):
    c, _, _ = world
    r = await c.get("/healthz")
    assert r.status_code == 503 and r.json()["last_cycle"] is None


async def walk(c, who: str, **params) -> tuple[list[dict], int]:
    seen, before, pages = [], None, 0
    while pages < 100:
        q = dict(params) | ({"before": before} if before else {})
        body = (await c.get("/api/feed", params=q, headers=h(who))).json()
        seen += body["posts"]
        pages += 1
        before = body["next_before"]
        if before is None:
            return seen, pages
    raise AssertionError("pagination never ended")


async def test_filtered_timelines_reach_old_posts(world):
    """250 newer posts from another account (or matching a muted word) must not
    hide older matching posts behind a 'timeline ended' cursor."""
    c, store, _ = world
    old = [add_story(store, n, ts=T - 10_000 - n)[1] for n in range(3)]
    for n in range(3, 253):
        add_story(store, n, source="ABC", account="world_wire", ts=T - n, text=f"budget news {n}")

    only, _ = await walk(c, "jack", account="arxiv_drop", limit=25)
    assert [p["id"] for p in only] == old

    await c.post("/api/mutes", json={"kind": "keyword", "value": "budget"}, headers=h("jack"))
    first = (await c.get("/api/feed", params={"limit": 25}, headers=h("jack"))).json()
    assert first["posts"] == [] and first["next_before"] is not None      # scan budget, not the end
    seen, pages = await walk(c, "jack", limit=25)
    assert [p["id"] for p in seen] == old and pages > 1

    everyone, _ = await walk(c, "partner", limit=25)                       # no mutes: all 253, no dupes
    ids = [p["id"] for p in everyone]
    assert len(ids) == len(set(ids)) == 253
