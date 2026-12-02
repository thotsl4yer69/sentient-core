"""Feed storage: one SQLite file (WAL) next to sc-core's memory database.

Everything here can be rebuilt from the sources except reactions and mutes, so
the feed uses ``synchronous=NORMAL``; a power cut can lose the last cycle, not
the file. All methods are blocking; callers use ``asyncio.to_thread``.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

import numpy as np

SCHEMA_VERSION = 1
DIM = 384

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS source_state (
    name TEXT PRIMARY KEY,
    etag TEXT,
    last_modified TEXT,
    last_attempt REAL,
    last_ok REAL,
    last_error TEXT,
    fails INTEGER NOT NULL DEFAULT 0,
    items_total INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS stories (
    id INTEGER PRIMARY KEY,
    created REAL NOT NULL,
    updated REAL NOT NULL,
    centroid BLOB NOT NULL,           -- float32[384], L2-normalised
    n_items INTEGER NOT NULL DEFAULT 1,
    head_item_id INTEGER,
    posted_sources INTEGER NOT NULL DEFAULT 0,
    breaking_at REAL
);
CREATE INDEX IF NOT EXISTS stories_by_updated ON stories(updated);
CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY,
    url_hash TEXT NOT NULL UNIQUE,
    url TEXT NOT NULL,
    title TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    extra TEXT NOT NULL DEFAULT '',
    author TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL,
    account TEXT NOT NULL,
    published REAL NOT NULL,
    fetched REAL NOT NULL,
    story_id INTEGER REFERENCES stories(id),
    embedding BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS items_by_story ON items(story_id, published);
CREATE INDEX IF NOT EXISTS items_by_fetched ON items(fetched);
CREATE TABLE IF NOT EXISTS posts (
    id INTEGER PRIMARY KEY,
    story_id INTEGER NOT NULL REFERENCES stories(id),
    kind TEXT NOT NULL CHECK (kind IN ('post', 'update')),
    account TEXT NOT NULL,
    text TEXT NOT NULL,
    skeptic TEXT NOT NULL DEFAULT '',
    via TEXT NOT NULL CHECK (via IN ('llm', 'title')),
    item_id INTEGER NOT NULL REFERENCES items(id),
    n_sources INTEGER NOT NULL,
    breaking INTEGER NOT NULL DEFAULT 0,
    ts REAL NOT NULL,                  -- timeline position
    created REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS posts_by_ts ON posts(ts);
CREATE INDEX IF NOT EXISTS posts_by_story ON posts(story_id, id);
CREATE TABLE IF NOT EXISTS reactions (
    user TEXT NOT NULL,
    post_id INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('like', 'bookmark')),
    ts REAL NOT NULL,
    PRIMARY KEY (user, post_id, kind)
);
CREATE TABLE IF NOT EXISTS mutes (
    user TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('account', 'keyword')),
    value TEXT NOT NULL,
    ts REAL NOT NULL,
    PRIMARY KEY (user, kind, value)
);
"""


def _blob(vec: np.ndarray) -> bytes:
    v = np.asarray(vec, dtype=np.float32)
    if v.shape != (DIM,):
        raise ValueError(f"embedding must be float32[{DIM}]")
    return v.tobytes()


def _vec(blob: bytes) -> np.ndarray:
    return np.frombuffer(blob, dtype=np.float32)


@dataclass
class ActiveStory:
    id: int
    centroid: np.ndarray
    n_items: int
    head_title: str


@dataclass
class ItemRow:
    id: int
    url: str
    title: str
    summary: str
    extra: str
    author: str
    source: str
    account: str
    published: float
    story_id: int


class FeedStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=NORMAL")
            self._db.execute("PRAGMA foreign_keys=ON")
            self._db.execute("PRAGMA busy_timeout=5000")
            self._db.executescript(_SCHEMA)
            row = self._db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            if row is None:
                self._db.execute("INSERT INTO meta VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
            elif int(row[0]) > SCHEMA_VERSION:
                raise RuntimeError(f"{self.path} has schema {row[0]}, newer than this sc-feed ({SCHEMA_VERSION})")

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _tx(self):
        return _Tx(self)

    # ── meta ──────────────────────────────────────────────────────────────
    def set_meta(self, key: str, value: object) -> None:
        with self._lock:
            self._db.execute("INSERT INTO meta VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                             (key, json.dumps(value)))

    def get_meta(self, key: str, default=None):
        with self._lock:
            row = self._db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return default if row is None else json.loads(row[0])

    # ── sources ───────────────────────────────────────────────────────────
    def source_state(self, name: str) -> dict:
        with self._lock:
            row = self._db.execute("SELECT * FROM source_state WHERE name=?", (name,)).fetchone()
        return dict(row) if row else {"name": name, "etag": None, "last_modified": None, "last_attempt": None,
                                      "last_ok": None, "last_error": None, "fails": 0, "items_total": 0}

    def record_fetch(self, name: str, *, now: float, ok: bool, etag: str | None = None,
                     last_modified: str | None = None, error: str | None = None, new_items: int = 0) -> None:
        with self._lock:
            self._db.execute("INSERT OR IGNORE INTO source_state(name) VALUES (?)", (name,))
            if ok:
                self._db.execute(
                    "UPDATE source_state SET etag=?, last_modified=?, last_attempt=?, last_ok=?, last_error=NULL, "
                    "fails=0, items_total=items_total+? WHERE name=?",
                    (etag, last_modified, now, now, new_items, name))
            else:
                self._db.execute(
                    "UPDATE source_state SET last_attempt=?, last_error=?, fails=fails+1 WHERE name=?",
                    (now, (error or "error")[:300], name))

    def all_source_states(self) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._db.execute("SELECT * FROM source_state ORDER BY name")]

    # ── items and stories ─────────────────────────────────────────────────
    def known_hashes(self, hashes: Iterable[str]) -> set[str]:
        hashes = list(hashes)
        found: set[str] = set()
        with self._lock:
            for i in range(0, len(hashes), 500):
                chunk = hashes[i:i + 500]
                marks = ",".join("?" * len(chunk))
                q = f"SELECT url_hash FROM items WHERE url_hash IN ({marks})"
                found.update(r[0] for r in self._db.execute(q, chunk))
        return found

    def active_stories(self, since: float) -> list[ActiveStory]:
        with self._lock:
            rows = self._db.execute(
                "SELECT s.id, s.centroid, s.n_items, COALESCE(i.title, '') AS head_title FROM stories s "
                "LEFT JOIN items i ON i.id = s.head_item_id WHERE s.updated >= ?", (since,)).fetchall()
        return [ActiveStory(r["id"], _vec(r["centroid"]).copy(), r["n_items"], r["head_title"]) for r in rows]

    def add_item_new_story(self, item: dict, embedding: np.ndarray, now: float) -> tuple[int, int]:
        with self._tx() as db:
            cur = db.execute("INSERT INTO stories(created, updated, centroid, n_items) VALUES (?, ?, ?, 1)",
                             (now, now, _blob(embedding)))
            story_id = cur.lastrowid
            item_id = self._insert_item(db, item, embedding, story_id, now)
            db.execute("UPDATE stories SET head_item_id=? WHERE id=?", (item_id, story_id))
        return item_id, story_id

    def add_item_to_story(self, item: dict, embedding: np.ndarray, story_id: int, centroid: np.ndarray,
                          now: float) -> int:
        with self._tx() as db:
            item_id = self._insert_item(db, item, embedding, story_id, now)
            db.execute("UPDATE stories SET updated=?, centroid=?, n_items=n_items+1 WHERE id=?",
                       (now, _blob(centroid), story_id))
        return item_id

    @staticmethod
    def _insert_item(db: sqlite3.Connection, item: dict, embedding: np.ndarray, story_id: int, now: float) -> int:
        cur = db.execute(
            "INSERT INTO items(url_hash, url, title, summary, extra, author, source, account, published, fetched, "
            "story_id, embedding) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (item["url_hash"], item["url"], item["title"], item.get("summary", ""), item.get("extra", ""),
             item.get("author", ""), item["source"], item["account"], item["published"], now, story_id,
             _blob(embedding)))
        return int(cur.lastrowid)

    def story_items(self, story_id: int) -> list[ItemRow]:
        with self._lock:
            rows = self._db.execute(
                "SELECT id, url, title, summary, extra, author, source, account, published, story_id FROM items "
                "WHERE story_id=? ORDER BY published, id", (story_id,)).fetchall()
        return [ItemRow(**dict(r)) for r in rows]

    def stories_to_write(self, since: float, update_new_sources: int) -> list[dict]:
        """Stories with no post yet, or with enough new sources since their last post."""
        with self._lock:
            rows = self._db.execute(
                """
                SELECT s.id, s.created, s.updated, s.posted_sources, s.breaking_at, s.n_items,
                       (SELECT COUNT(DISTINCT source) FROM items WHERE story_id = s.id) AS n_sources,
                       (SELECT MAX(published) FROM items WHERE story_id = s.id) AS newest,
                       (SELECT COUNT(*) FROM posts WHERE story_id = s.id) AS n_posts
                FROM stories s WHERE s.updated >= ?
                """, (since,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            if d["n_posts"] == 0 or d["n_sources"] - d["posted_sources"] >= update_new_sources:
                out.append(d)
        return out

    def sources_since(self, story_id: int, since: float) -> int:
        """Distinct outlets that *published* on this story since ``since``. Publication
        time, not fetch time: a first fetch (or a newly added source) ingests up to
        item_max_age_h of backlog at once, which must not look like fresh coverage."""
        with self._lock:
            return int(self._db.execute(
                "SELECT COUNT(DISTINCT source) FROM items WHERE story_id=? AND published >= ?",
                (story_id, since)).fetchone()[0])

    def mark_breaking(self, story_id: int, now: float) -> bool:
        """True the first time only."""
        with self._lock:
            cur = self._db.execute("UPDATE stories SET breaking_at=? WHERE id=? AND breaking_at IS NULL",
                                   (now, story_id))
            return cur.rowcount == 1

    def last_post(self, story_id: int) -> dict | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM posts WHERE story_id=? ORDER BY id DESC LIMIT 1",
                                   (story_id,)).fetchone()
        return dict(row) if row else None

    def add_post(self, *, story_id: int, kind: str, account: str, text: str, skeptic: str, via: str,
                 item_id: int, n_sources: int, breaking: bool, ts: float, now: float) -> int:
        with self._tx() as db:
            cur = db.execute(
                "INSERT INTO posts(story_id, kind, account, text, skeptic, via, item_id, n_sources, breaking, ts, "
                "created) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (story_id, kind, account, text, skeptic, via, item_id, n_sources, int(breaking), ts, now))
            db.execute("UPDATE stories SET posted_sources=? WHERE id=?", (n_sources, story_id))
        return int(cur.lastrowid)

    # ── reading the timeline ──────────────────────────────────────────────
    def posts_between(self, since: float, before: float, limit: int, before_id: int | None = None,
                      account: str | None = None) -> list[dict]:
        """Posts with ``since <= ts`` strictly before the cursor ``(before, before_id)``,
        newest first, optionally from one account. ``before_id=None`` means every
        post at ``ts == before`` is excluded too."""
        bid = -1 if before_id is None else before_id
        with self._lock:
            rows = self._db.execute(
                """
                SELECT p.*, i.url, i.title AS item_title, i.source, i.extra, i.published,
                       s.centroid, s.breaking_at,
                       (SELECT COUNT(DISTINCT source) FROM items WHERE story_id = p.story_id) AS story_sources,
                       (SELECT COUNT(*) FROM posts q WHERE q.story_id = p.story_id) AS story_posts
                FROM posts p JOIN items i ON i.id = p.item_id JOIN stories s ON s.id = p.story_id
                WHERE p.ts >= ? AND (p.ts < ? OR (p.ts = ? AND p.id < ?)) AND (? IS NULL OR p.account = ?)
                ORDER BY p.ts DESC, p.id DESC LIMIT ?
                """, (since, before, before, bid, account, account, limit)).fetchall()
        return [dict(r) for r in rows]

    def post(self, post_id: int) -> dict | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM posts WHERE id=?", (post_id,)).fetchone()
        return dict(row) if row else None

    def story_posts(self, story_id: int) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT p.*, i.url, i.source, i.extra, i.published FROM posts p JOIN items i ON i.id = p.item_id "
                "WHERE p.story_id=? ORDER BY p.id", (story_id,)).fetchall()
        return [dict(r) for r in rows]

    def story(self, story_id: int) -> dict | None:
        with self._lock:
            row = self._db.execute("SELECT id, created, updated, n_items, breaking_at FROM stories WHERE id=?",
                                   (story_id,)).fetchone()
        return dict(row) if row else None

    # ── reactions and mutes ───────────────────────────────────────────────
    def react(self, user: str, post_id: int, kind: str, on: bool, now: float) -> None:
        with self._lock:
            if on:
                self._db.execute("INSERT OR IGNORE INTO reactions VALUES (?, ?, ?, ?)", (user, post_id, kind, now))
            else:
                self._db.execute("DELETE FROM reactions WHERE user=? AND post_id=? AND kind=?", (user, post_id, kind))

    def reactions_for(self, user: str, post_ids: list[int]) -> dict[int, set[str]]:
        out: dict[int, set[str]] = {}
        if not post_ids:
            return out
        with self._lock:
            marks = ",".join("?" * len(post_ids))
            q = f"SELECT post_id, kind FROM reactions WHERE user=? AND post_id IN ({marks})"
            for r in self._db.execute(q, [user, *post_ids]):
                out.setdefault(r[0], set()).add(r[1])
        return out

    def liked_centroids(self, user: str, limit: int = 200) -> np.ndarray:
        with self._lock:
            rows = self._db.execute(
                "SELECT DISTINCT s.centroid FROM reactions r JOIN posts p ON p.id = r.post_id "
                "JOIN stories s ON s.id = p.story_id WHERE r.user=? ORDER BY r.ts DESC LIMIT ?",
                (user, limit)).fetchall()
        if not rows:
            return np.zeros((0, DIM), dtype=np.float32)
        return np.stack([_vec(r[0]) for r in rows])

    def bookmarks(self, user: str, limit: int = 100) -> list[int]:
        with self._lock:
            return [r[0] for r in self._db.execute(
                "SELECT post_id FROM reactions WHERE user=? AND kind='bookmark' ORDER BY ts DESC LIMIT ?",
                (user, limit))]

    def posts_by_ids(self, ids: list[int]) -> list[dict]:
        if not ids:
            return []
        with self._lock:
            marks = ",".join("?" * len(ids))
            q = f"""
                SELECT p.*, i.url, i.title AS item_title, i.source, i.extra, i.published, s.centroid, s.breaking_at,
                       (SELECT COUNT(DISTINCT source) FROM items WHERE story_id = p.story_id) AS story_sources,
                       (SELECT COUNT(*) FROM posts q WHERE q.story_id = p.story_id) AS story_posts
                FROM posts p JOIN items i ON i.id = p.item_id JOIN stories s ON s.id = p.story_id
                WHERE p.id IN ({marks})"""
            rows = {r["id"]: dict(r) for r in self._db.execute(q, ids)}
        return [rows[i] for i in ids if i in rows]

    def mutes(self, user: str) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._db.execute(
                "SELECT kind, value, ts FROM mutes WHERE user=? ORDER BY ts", (user,))]

    def set_mute(self, user: str, kind: str, value: str, on: bool, now: float) -> None:
        with self._lock:
            if on:
                self._db.execute("INSERT OR IGNORE INTO mutes VALUES (?, ?, ?, ?)", (user, kind, value, now))
            else:
                self._db.execute("DELETE FROM mutes WHERE user=? AND kind=? AND value=?", (user, kind, value))

    # ── housekeeping ──────────────────────────────────────────────────────
    def prune(self, older_than: float) -> int:
        """Drop stories (and their items/posts) untouched since ``older_than``,
        except ones somebody bookmarked."""
        with self._tx() as db:
            ids = [r[0] for r in db.execute(
                "SELECT s.id FROM stories s WHERE s.updated < ? AND NOT EXISTS ("
                " SELECT 1 FROM posts p JOIN reactions r ON r.post_id = p.id "
                " WHERE p.story_id = s.id AND r.kind = 'bookmark')", (older_than,))]
            for i in range(0, len(ids), 500):
                chunk = ids[i:i + 500]
                marks = ",".join("?" * len(chunk))
                db.execute(f"DELETE FROM reactions WHERE post_id IN (SELECT id FROM posts WHERE story_id IN ({marks}))",
                           chunk)
                db.execute(f"DELETE FROM posts WHERE story_id IN ({marks})", chunk)
                db.execute(f"UPDATE stories SET head_item_id=NULL WHERE id IN ({marks})", chunk)
                db.execute(f"DELETE FROM items WHERE story_id IN ({marks})", chunk)
                db.execute(f"DELETE FROM stories WHERE id IN ({marks})", chunk)
        return len(ids)

    def stats(self) -> dict:
        with self._lock:
            def one(q: str) -> int:
                return int(self._db.execute(q).fetchone()[0])
            return {"items": one("SELECT COUNT(*) FROM items"), "stories": one("SELECT COUNT(*) FROM stories"),
                    "posts": one("SELECT COUNT(*) FROM posts"),
                    "llm_posts": one("SELECT COUNT(*) FROM posts WHERE via='llm'")}

    def check(self) -> bool:
        with self._lock:
            try:
                return self._db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
            except sqlite3.DatabaseError:
                return False


class _Tx:
    def __init__(self, store: FeedStore):
        self.store = store

    def __enter__(self) -> sqlite3.Connection:
        self.store._lock.acquire()
        self.store._db.execute("BEGIN IMMEDIATE")
        return self.store._db

    def __exit__(self, exc_type, exc, tb):
        try:
            self.store._db.execute("ROLLBACK" if exc_type else "COMMIT")
        finally:
            self.store._lock.release()
        return False

