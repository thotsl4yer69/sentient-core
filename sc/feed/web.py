"""HTTP: the PWA shell (no data, no auth) and a JSON API (bearer token per person).

Tokens are sc-core's: anyone with a ``chat`` (or ``admin``) token reads the
feed as themselves; likes, bookmarks and mutes are per person. Service tokens
(``speaker``, ``background``) are refused.
"""

from __future__ import annotations

import asyncio
import math
import time
from importlib import resources
from typing import Any

import numpy as np
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from sc.auth import AuthError, Principal, TokenStore, authenticate
from sc.feed import rank
from sc.feed.config import FeedSettings
from sc.feed.store import FeedStore

STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/sw.js": ("sw.js", "text/javascript; charset=utf-8"),
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
}
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
                               "connect-src 'self'; manifest-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
                               "form-action 'self'",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
}
MAX_LIMIT = 60


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


class MuteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: str = Field(pattern="^(account|keyword)$")
    value: str = Field(min_length=2, max_length=60)


def _static(name: str) -> bytes:
    return resources.files("sc.feed").joinpath("web", name).read_bytes()


def create_app(settings: FeedSettings, store: FeedStore, tokens: TokenStore, *,
               refresh: asyncio.Event | None = None, llm_enabled: bool = False, clock=time.time) -> FastAPI:
    app = FastAPI(title="sc-feed", docs_url=None, redoc_url=None, openapi_url=None)
    accounts = {a.handle: a for a in settings.accounts}
    weights_by_source = {s.name: s.weight for s in settings.sources}
    assets = {path: (_static(name), ctype) for path, (name, ctype) in STATIC.items()}

    @app.middleware("http")
    async def _headers(request: Request, call_next):
        response = await call_next(request)
        for k, v in SECURITY_HEADERS.items():
            response.headers.setdefault(k, v)
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(ApiError)
    async def _api_error(_: Request, exc: ApiError):
        return JSONResponse({"error": {"code": exc.code, "message": exc.message}}, status_code=exc.status)

    @app.exception_handler(AuthError)
    async def _auth_error(_: Request, exc: AuthError):
        return JSONResponse({"error": {"code": exc.code, "message": exc.message}}, status_code=exc.status,
                            headers={"WWW-Authenticate": "Bearer"})

    def person(request: Request) -> Principal:
        who = authenticate(tokens, request.headers.get("authorization"))
        if who.can("speaker") or who.can("background") or not (who.can("chat") or who.can("admin")):
            raise ApiError(403, "people_only", "This is a service token; use your own.")
        return who

    def account_json(handle: str) -> dict:
        a = accounts.get(handle)
        return {"handle": handle, "name": a.name if a else handle}

    async def mutes_for(user: str) -> tuple[set[str], list[str]]:
        rows = await asyncio.to_thread(store.mutes, user)
        return ({r["value"] for r in rows if r["kind"] == "account"},
                [r["value"].lower() for r in rows if r["kind"] == "keyword"])

    def visible(p: dict, muted_accounts: set[str], muted_words: list[str], account: str | None) -> bool:
        if account and p["account"] != account:
            return False
        if p["account"] in muted_accounts:
            return False
        hay = f"{p['text']} {p.get('item_title') or ''}".lower()
        return not any(w in hay for w in muted_words)

    def post_json(p: dict, reactions: dict[int, set[str]], score: rank.Score | None = None) -> dict:
        mine = reactions.get(p["id"], set())
        out: dict[str, Any] = {
            "id": p["id"], "story_id": p["story_id"], "kind": p["kind"], "account": account_json(p["account"]),
            "text": p["text"], "skeptic": p["skeptic"], "via": p["via"], "url": p["url"], "source": p["source"],
            "extra": p["extra"], "published": p["published"], "ts": p["ts"],
            "n_sources": p.get("story_sources", p["n_sources"]), "thread": p.get("story_posts", 1),
            "breaking": p.get("breaking_at") is not None, "liked": "like" in mine, "bookmarked": "bookmark" in mine,
        }
        if score is not None:
            out["score"] = {"total": round(score.total, 3), "recency": round(score.recency, 3),
                            "coverage": round(score.coverage, 3), "affinity": round(score.affinity, 3),
                            "breaking": score.breaking}
        return out

    async def ranked(user: str, since: float, account: str | None) -> list[tuple[rank.Score, dict]]:
        now = clock()
        rows = await asyncio.to_thread(store.posts_between, since, math.inf, 800)
        muted_a, muted_w = await mutes_for(user)
        pref = rank.preference(await asyncio.to_thread(store.liked_centroids, user))
        latest: dict[int, dict] = {}
        for p in rows:                                   # newest post per story only
            if p["story_id"] not in latest and visible(p, muted_a, muted_w, account):
                latest[p["story_id"]] = p
        scored = []
        for p in latest.values():
            centroid = np.frombuffer(p["centroid"], dtype=np.float32)
            sc = rank.score(now=now, newest=max(p["published"], p["ts"] if p["kind"] == "update" else 0),
                            n_sources=p["story_sources"], weight=weights_by_source.get(p["source"], 1.0),
                            breaking=p["breaking_at"] is not None, centroid=centroid, pref=pref,
                            half_life_h=settings.half_life_h)
            scored.append((sc, p))
        scored.sort(key=lambda t: t[0].total, reverse=True)
        return scored

    # ── shell ─────────────────────────────────────────────────────────────
    for path in STATIC:
        def make(path=path):
            async def serve():
                body, ctype = assets[path]
                headers = {"Cache-Control": "no-cache"}
                if path == "/sw.js":
                    headers["Service-Worker-Allowed"] = "/"
                return Response(body, media_type=ctype, headers=headers)
            return serve
        app.add_api_route(path, make(), methods=["GET"], include_in_schema=False)

    @app.get("/healthz")
    async def healthz():
        last = await asyncio.to_thread(store.get_meta, "last_cycle")
        db_ok = await asyncio.to_thread(store.check)
        stale = last is None or clock() - last["started"] > 3 * settings.cycle_s + 600
        status = "ok" if db_ok and not stale else "degraded"
        return JSONResponse({"status": status, "db": "ok" if db_ok else "corrupt",
                             "last_cycle": None if last is None else last["started"]},
                            status_code=200 if status == "ok" else 503)

    # ── API ───────────────────────────────────────────────────────────────
    @app.get("/api/me")
    async def me(request: Request):
        who = person(request)
        return {"user": who.user, "title": settings.title,
                "accounts": [account_json(a.handle) for a in settings.accounts],
                "cycle_s": settings.cycle_s, "llm": llm_enabled}

    @app.get("/api/feed")
    async def feed(request: Request, mode: str = "latest", before: str | None = None, offset: int = 0,
                   limit: int = 30, account: str | None = None):
        who = person(request)
        limit = max(1, min(limit, MAX_LIMIT))
        if mode == "top":
            scored = await ranked(who.user, clock() - settings.story_window_h * 3600, account)
            page = scored[max(0, offset): max(0, offset) + limit]
            reactions = await asyncio.to_thread(store.reactions_for, who.user, [p["id"] for _, p in page])
            nxt = offset + limit if offset + limit < len(scored) else None
            return {"mode": "top", "posts": [post_json(p, reactions, s) for s, p in page], "next_offset": nxt}
        if mode != "latest":
            raise ApiError(400, "bad_mode", "mode must be latest or top")
        muted_a, muted_w = await mutes_for(who.user)
        out: list[dict] = []
        cursor: tuple[float, int | None] = (math.inf, None)
        if before:
            try:
                ts_s, _, id_s = before.partition(":")
                cursor = (float(ts_s), int(id_s) if id_s else None)
            except ValueError:
                raise ApiError(400, "bad_cursor", "before must be '<ts>:<id>'") from None
        # The account filter runs in SQL; keyword/account mutes are applied here,
        # scanning at most a few pages per request. If that budget runs out
        # before the data does, hand back the scan position so the client
        # carries on, rather than reporting the end of the timeline.
        exhausted = False
        for _ in range(5):
            rows = await asyncio.to_thread(store.posts_between, 0.0, cursor[0], limit * 2, cursor[1], account)
            if len(rows) < limit * 2:
                exhausted = True
            if not rows:
                break
            for p in rows:
                cursor = (p["ts"], p["id"])
                if visible(p, muted_a, muted_w, None):
                    out.append(p)
                    if len(out) == limit:
                        break
            if len(out) == limit or exhausted:
                break
        reactions = await asyncio.to_thread(store.reactions_for, who.user, [p["id"] for p in out])
        if len(out) == limit:
            nxt = f"{out[-1]['ts']!r}:{out[-1]['id']}"
        elif not exhausted:
            nxt = f"{cursor[0]!r}:{cursor[1]}"
        else:
            nxt = None
        return {"mode": "latest", "posts": [post_json(p, reactions) for p in out], "next_before": nxt}

    @app.get("/api/catchup")
    async def catchup(request: Request, since: float, limit: int = 15):
        who = person(request)
        since = max(since, clock() - 7 * 86400)
        scored = await ranked(who.user, since, None)
        page = scored[: max(1, min(limit, MAX_LIMIT))]
        reactions = await asyncio.to_thread(store.reactions_for, who.user, [p["id"] for _, p in page])
        return {"since": since, "total": len(scored), "posts": [post_json(p, reactions, s) for s, p in page]}

    @app.get("/api/story/{story_id}")
    async def story(story_id: int, request: Request):
        who = person(request)
        st = await asyncio.to_thread(store.story, story_id)
        if st is None:
            raise ApiError(404, "unknown_story", "No such story.")
        posts = await asyncio.to_thread(store.story_posts, story_id)
        items = await asyncio.to_thread(store.story_items, story_id)
        reactions = await asyncio.to_thread(store.reactions_for, who.user, [p["id"] for p in posts])
        return {
            "story": {"id": st["id"], "breaking": st["breaking_at"] is not None, "n_items": st["n_items"],
                      "updated": st["updated"]},
            "posts": [post_json({**p, "breaking_at": st["breaking_at"], "story_sources": len({i.source for i in items}),
                                 "story_posts": len(posts)}, reactions) for p in posts],
            "items": [{"source": i.source, "title": i.title, "url": i.url, "published": i.published,
                       "extra": i.extra, "author": i.author} for i in items],
        }

    @app.api_route("/api/posts/{post_id}/{kind}", methods=["PUT", "DELETE"])
    async def react(post_id: int, kind: str, request: Request):
        who = person(request)
        if kind not in ("like", "bookmark"):
            raise ApiError(404, "unknown_reaction", "like or bookmark")
        if await asyncio.to_thread(store.post, post_id) is None:
            raise ApiError(404, "unknown_post", "No such post.")
        on = request.method == "PUT"
        await asyncio.to_thread(store.react, who.user, post_id, kind, on, clock())
        return {"post_id": post_id, kind: on}

    @app.get("/api/bookmarks")
    async def bookmarks(request: Request):
        who = person(request)
        ids = await asyncio.to_thread(store.bookmarks, who.user)
        rows = await asyncio.to_thread(store.posts_by_ids, ids)
        reactions = await asyncio.to_thread(store.reactions_for, who.user, ids)
        return {"posts": [post_json(p, reactions) for p in rows]}

    @app.get("/api/mutes")
    async def list_mutes(request: Request):
        who = person(request)
        return {"mutes": await asyncio.to_thread(store.mutes, who.user)}

    @app.post("/api/mutes")
    async def add_mute(body: MuteBody, request: Request):
        who = person(request)
        value = body.value.strip().lower() if body.kind == "keyword" else body.value.strip()
        if body.kind == "account" and value not in accounts:
            raise ApiError(400, "unknown_account", "No such account.")
        await asyncio.to_thread(store.set_mute, who.user, body.kind, value, True, clock())
        return {"muted": {"kind": body.kind, "value": value}}

    @app.delete("/api/mutes")
    async def del_mute(kind: str, value: str, request: Request):
        who = person(request)
        await asyncio.to_thread(store.set_mute, who.user, kind, value, False, clock())
        return {"unmuted": {"kind": kind, "value": value}}

    @app.get("/api/status")
    async def status(request: Request):
        person(request)
        return {"last_cycle": await asyncio.to_thread(store.get_meta, "last_cycle"),
                "sources": await asyncio.to_thread(store.all_source_states),
                "store": await asyncio.to_thread(store.stats), "llm": llm_enabled}

    @app.post("/api/refresh")
    async def do_refresh(request: Request):
        person(request)
        if refresh is not None:
            refresh.set()
        return {"refresh": refresh is not None}

    return app
