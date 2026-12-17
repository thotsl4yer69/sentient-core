"""Consolidated facts and versioned core blocks, in the same SQLite file as memory.py.

Raw memories (memory.py) are what people said, word for word. Facts are the short, current
statements a background job distils from them ("Jack's sister is Mia"). A fact that stops being
true is never erased: it gets ``valid_until`` and, if something replaced it, ``superseded_by``,
so the history stays and a bad consolidation can be undone.

Core blocks are small named texts that go into every prompt for the right audience:

* ``person:<id>``: built from that person's top facts, no model involved. Shown only when that
  person is alone, because the facts can include things said only to Cortana.
* ``self``: Cortana's own running notes on how she works with the owner, written by the nightly
  reflection (mind.py). Every version is kept; ``rollback_block`` puts an older one back.

Same privacy rule as memory.py: a fact is visible to a session iff the session's people are a
subset of the people who heard what it came from.

The tables are added with CREATE ... IF NOT EXISTS and the schema version is not bumped, so a
build without this module opens the same database unchanged (rollback keeps working).

Provenance (Phase 5): facts and core blocks carry ``origin``, derived from the source
messages. Only ``owner`` lines consolidate — ``ha_assist``/``import``/``test``/``unknown``
lines are excluded in ``pending()`` and refused in ``add()`` — so Assist talk (anyone in
the house, collapsed to Jack) can be recalled in session but never becomes a fact about
Jack. The column is additive; rows from before it read ``unknown`` (honest: their source
wasn't recorded), stay visible, and are labelled as such in recall. Back up the DB
before deploying anyway.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np

from sc.memory import MemoryStore, Session
from sc.memory_gate import OWNER, UNKNOWN, clean_origin, consolidatable, derived_origin

logger = logging.getLogger("sc.facts")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS facts (
    id INTEGER PRIMARY KEY,
    subject TEXT NOT NULL,              -- the person the fact is about
    participants TEXT NOT NULL,         -- JSON sorted list: who heard what it came from
    text TEXT NOT NULL,
    ts REAL NOT NULL,                   -- when it was made
    valid_until REAL,                   -- set when it stopped being true (or was forgotten)
    superseded_by INTEGER,              -- the fact that replaced it, if any
    sources TEXT NOT NULL DEFAULT '[]', -- JSON message ids it came from
    importance REAL NOT NULL DEFAULT 0.5,
    embedding BLOB NOT NULL             -- float32[384], L2-normalised
);
CREATE INDEX IF NOT EXISTS facts_current ON facts(valid_until, subject);
CREATE TABLE IF NOT EXISTS core_blocks (
    name TEXT NOT NULL,
    version INTEGER NOT NULL,
    text TEXT NOT NULL,
    ts REAL NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (name, version)
);
CREATE TABLE IF NOT EXISTS consolidation (
    session_id TEXT PRIMARY KEY,
    upto INTEGER NOT NULL DEFAULT 0,    -- last message id consolidated
    attempts INTEGER NOT NULL DEFAULT 0,
    ts REAL NOT NULL DEFAULT 0
);
"""

FACT_MAX_CHARS = 160


@dataclass(frozen=True)
class Fact:
    id: int
    subject: str
    participants: tuple[str, ...]
    text: str
    ts: float
    score: float = 0.0
    origin: str = UNKNOWN   # derived from source messages; pre-Phase-5 rows: unknown


@dataclass(frozen=True)
class Pending:
    """A session with owner-origin user lines not yet consolidated."""
    session: Session
    lines: list[tuple[int, str, str]]   # (message id, speaker, text), owner origin only
    origins: tuple[str, ...] = ()       # origin of each line, parallel to lines
    scanned_upto: int = 0               # last message id looked at, incl. excluded lines

    @property
    def origin(self) -> str:
        return derived_origin(self.origins)


@dataclass(frozen=True)
class Block:
    name: str
    version: int
    text: str
    ts: float
    reason: str
    origin: str = UNKNOWN


class FactStore:
    """Shares MemoryStore's connection and lock (one writer, one file)."""

    def __init__(self, store: MemoryStore, *, dedupe_threshold: float = 0.92):
        self.store = store
        self.encoder = store.encoder
        self.dedupe_threshold = dedupe_threshold
        with store._lock:
            store._db.executescript(_SCHEMA)
            for table in ("facts", "core_blocks"):   # additive only; old builds ignore it
                cols = {r[1] for r in store._db.execute(f"PRAGMA table_info({table})")}
                if "origin" not in cols:
                    store._db.execute(
                        f"ALTER TABLE {table} ADD COLUMN origin TEXT NOT NULL DEFAULT 'unknown'")
        self._ids: list[int] = []
        self._who: list[frozenset[str]] = []
        self._subject: list[str] = []
        self._vecs = np.zeros((0, 384), dtype=np.float16)
        self._load_index()

    # ── index of current facts ────────────────────────────────────────────
    def _load_index(self) -> None:
        with self.store._lock:
            rows = self.store._db.execute(
                "SELECT id, participants, subject, embedding FROM facts WHERE valid_until IS NULL ORDER BY id"
            ).fetchall()
        self._ids = [r[0] for r in rows]
        self._who = [frozenset(json.loads(r[1])) for r in rows]
        self._subject = [r[2] for r in rows]
        self._vecs = (np.stack([np.frombuffer(r[3], dtype=np.float32) for r in rows]).astype(np.float16)
                      if rows else np.zeros((0, 384), dtype=np.float16))

    def _vec(self, text: str) -> np.ndarray:
        return np.asarray(self.encoder.encode(text.strip()), dtype=np.float32)

    # ── reading ───────────────────────────────────────────────────────────
    def recall(self, session: Session, query: str, *, k: int, min_score: float = 0.35) -> list[Fact]:
        """Best ``k`` current facts visible to ``session`` for ``query``."""
        if k <= 0 or not query.strip() or not self._ids:
            return []
        q = self._vec(query)
        present = frozenset(session.participants)
        with self.store._lock:
            visible = np.fromiter((present <= w for w in self._who), dtype=bool, count=len(self._who))
            if not visible.any():
                return []
            sims = self._vecs.astype(np.float32) @ q
            sims[~visible] = -1.0
            order = [int(i) for i in np.argsort(-sims)[:k] if sims[i] >= min_score]
            ids = [self._ids[i] for i in order]
            score = {self._ids[i]: float(sims[i]) for i in order}
        return sorted(self._rows(ids, score), key=lambda f: -f.score)

    def visible(self, session: Session, *, subject: str | None = None, limit: int = 50) -> list[Fact]:
        """Current facts this session may see, most important and newest first."""
        present = frozenset(session.participants)
        with self.store._lock:
            ids = [fid for fid, who, subj in zip(self._ids, self._who, self._subject)
                   if present <= who and (subject is None or subj == subject)]
        if not ids:
            return []
        facts = self._rows(ids, {}, order="importance DESC, ts DESC")
        return facts[:limit]

    def exact_audience(self, participants: Sequence[str]) -> list[Fact]:
        """Current facts heard by exactly these people: the only ones a consolidation of their
        session may change (changing a wider fact from a narrower talk would leak it)."""
        who = frozenset(participants)
        with self.store._lock:
            ids = [fid for fid, w in zip(self._ids, self._who) if w == who]
        return self._rows(ids, {}, order="ts DESC") if ids else []

    def _rows(self, ids: list[int], score: dict[int, float], order: str = "id") -> list[Fact]:
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        with self.store._lock:
            rows = self.store._db.execute(
                f"SELECT id, subject, participants, text, ts, origin FROM facts WHERE id IN ({marks}) ORDER BY {order}",
                ids,
            ).fetchall()
        return [Fact(r[0], r[1], tuple(json.loads(r[2])), r[3], r[4], score.get(r[0], 0.0),
                     clean_origin(r[5])) for r in rows]

    def history(self, fact_id: int) -> list[dict]:
        """A fact and everything it replaced, oldest first (for the API and for undoing)."""
        chain: list[dict] = []
        with self.store._lock:
            cur = fact_id
            seen: set[int] = set()
            while cur is not None and cur not in seen:
                seen.add(cur)
                row = self.store._db.execute(
                    "SELECT id, subject, text, ts, valid_until, superseded_by, origin FROM facts WHERE id=?", (cur,)
                ).fetchone()
                if row is None:
                    break
                chain.append({"id": row[0], "subject": row[1], "text": row[2], "ts": row[3],
                              "valid_until": row[4], "superseded_by": row[5],
                              "origin": clean_origin(row[6])})
                prev = self.store._db.execute("SELECT id FROM facts WHERE superseded_by=?", (cur,)).fetchone()
                cur = prev[0] if prev else None
        return list(reversed(chain))

    # ── writing ───────────────────────────────────────────────────────────
    def add(self, subject: str, participants: Sequence[str], text: str, *, sources: Sequence[int] = (),
            importance: float = 0.5, now: float | None = None, replaces: int | None = None,
            origin: str = OWNER) -> int | None:
        """Add a fact; with ``replaces`` the old one is superseded in the same transaction.
        A near-duplicate of a current fact with the same audience and subject is a no-op
        (returns that fact's id). Non-owner origins are refused (returns None): facts
        about a person only ever come from that person's own talk (Phase 5)."""
        if not consolidatable(origin):
            logger.warning("refused fact from non-owner origin %r: %r", origin, text[:80])
            return None
        now = time.time() if now is None else now
        text = " ".join(text.split())[:FACT_MAX_CHARS]
        if len(text) < 4:
            return None
        who = frozenset(p.lower() for p in participants)
        subject = subject.lower()
        vec = self._vec(text)
        with self.store._tx() as db:
            if self._ids:
                sims = self._vecs.astype(np.float32) @ vec
                for idx in np.argsort(-sims)[:5]:
                    if sims[idx] < self.dedupe_threshold:
                        break
                    if self._who[idx] == who and self._subject[idx] == subject and self._ids[idx] != replaces:
                        if replaces is not None:  # the "update" says the same as another current fact
                            db.execute("UPDATE facts SET valid_until=?, superseded_by=? WHERE id=? "
                                       "AND valid_until IS NULL", (now, self._ids[idx], replaces))
                            self._drop(replaces)
                        return self._ids[idx]
            cur = db.execute(
                "INSERT INTO facts(subject, participants, text, ts, sources, importance, embedding, origin) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (subject, json.dumps(sorted(who)), text, now, json.dumps(list(sources)), importance,
                 vec.tobytes(), clean_origin(origin)),
            )
            fid = int(cur.lastrowid)
            if replaces is not None:
                db.execute("UPDATE facts SET valid_until=?, superseded_by=? WHERE id=? AND valid_until IS NULL",
                           (now, fid, replaces))
        if replaces is not None:
            self._drop(replaces)
        self._ids.append(fid)
        self._who.append(who)
        self._subject.append(subject)
        self._vecs = np.vstack([self._vecs, vec.astype(np.float16)[None, :]])
        return fid

    def retire(self, fact_ids: Sequence[int], *, now: float | None = None) -> int:
        """Mark facts no longer true (they stay in the table, out of every prompt)."""
        if not fact_ids:
            return 0
        now = time.time() if now is None else now
        marks = ",".join("?" * len(fact_ids))
        with self.store._tx() as db:
            n = db.execute(f"UPDATE facts SET valid_until=? WHERE id IN ({marks}) AND valid_until IS NULL",
                           [now, *fact_ids]).rowcount
        for fid in fact_ids:
            self._drop(fid)
        return n

    def restore(self, fact_id: int) -> bool:
        """Undo: make a retired fact current again, and retire whatever replaced it."""
        with self.store._tx() as db:
            row = db.execute("SELECT superseded_by, valid_until FROM facts WHERE id=?", (fact_id,)).fetchone()
            if row is None or row[1] is None:
                return False
            if row[0] is not None:
                db.execute("UPDATE facts SET valid_until=? WHERE id=? AND valid_until IS NULL", (time.time(), row[0]))
            db.execute("UPDATE facts SET valid_until=NULL, superseded_by=NULL WHERE id=?", (fact_id,))
        self._load_index()
        return True

    def _drop(self, fid: int) -> None:
        try:
            i = self._ids.index(fid)
        except ValueError:
            return
        del self._ids[i], self._who[i], self._subject[i]
        self._vecs = np.delete(self._vecs, i, axis=0)

    # ── consolidation bookkeeping ─────────────────────────────────────────
    def pending(self, *, idle_s: float, now: float | None = None, max_lines: int = 12) -> list[Pending]:
        """Sessions quiet for ``idle_s`` with user lines after their consolidation mark.
        At most ``max_lines`` lines each (oldest first); the rest wait for the next pass.
        Only owner-origin lines are returned for consolidation; non-owner lines in the
        batch are skipped but counted in ``scanned_upto`` so the mark still advances
        past them (they stay in the log/memory, labelled, just never become facts)."""
        now = time.time() if now is None else now
        with self.store._lock:
            rows = self.store._db.execute(
                "SELECT s.id, s.participants, s.started, s.last_active, COALESCE(c.upto, 0) "
                "FROM sessions s LEFT JOIN consolidation c ON c.session_id = s.id "
                "WHERE s.last_active <= ? AND COALESCE(c.attempts, 0) < 3 "
                "AND EXISTS (SELECT 1 FROM messages m WHERE m.session_id = s.id AND m.role = 'user' "
                "AND m.id > COALESCE(c.upto, 0)) ORDER BY s.last_active LIMIT 10",
                (now - idle_s,),
            ).fetchall()
            out = []
            for sid, who, started, last, upto in rows:
                rows = self.store._db.execute(
                    "SELECT id, speaker, content, origin FROM messages WHERE session_id=? AND role='user' AND id>? "
                    "ORDER BY id LIMIT ?", (sid, upto, max_lines),
                ).fetchall()
                kept = [r for r in rows if consolidatable(r[3])]
                if kept:
                    out.append(Pending(Session(sid, tuple(json.loads(who)), started, last),
                                       [(r[0], r[1], r[2]) for r in kept],
                                       tuple(clean_origin(r[3]) for r in kept),
                                       scanned_upto=rows[-1][0] if rows else upto))
                elif rows:
                    # Nothing consolidatable in this batch: advance past it here, or
                    # an Assist-only session would be rescanned forever.
                    self.mark(sid, rows[-1][0])
        return out

    def mark(self, session_id: str, upto: int, *, failed: bool = False) -> None:
        with self.store._tx() as db:
            if failed:
                db.execute("INSERT INTO consolidation(session_id, upto, attempts, ts) VALUES (?, 0, 1, ?) "
                           "ON CONFLICT(session_id) DO UPDATE SET attempts = attempts + 1, ts = excluded.ts",
                           (session_id, time.time()))
            else:
                db.execute("INSERT INTO consolidation(session_id, upto, attempts, ts) VALUES (?, ?, 0, ?) "
                           "ON CONFLICT(session_id) DO UPDATE SET upto = MAX(upto, excluded.upto), attempts = 0, "
                           "ts = excluded.ts", (session_id, upto, time.time()))

    def owner_lines_since(self, owner: str, since: float, *, limit: int = 40) -> list[tuple[str, str]]:
        """(role, text) from sessions where the owner was alone, newest ``limit`` lines, oldest first.
        Only these feed the self block, which is shown only when the owner is alone.
        Owner origin only: Assist talk collapsed to the owner must not shape her notes."""
        with self.store._lock:
            rows = self.store._db.execute(
                "SELECT m.role, m.content FROM messages m JOIN sessions s ON s.id = m.session_id "
                "WHERE s.participants = ? AND m.ts >= ? AND m.origin = 'owner' ORDER BY m.id DESC LIMIT ?",
                (json.dumps([owner]), since, limit),
            ).fetchall()
        return list(reversed(rows))

    # ── core blocks ───────────────────────────────────────────────────────
    def block(self, name: str) -> Block | None:
        with self.store._lock:
            row = self.store._db.execute(
                "SELECT name, version, text, ts, reason, origin FROM core_blocks WHERE name=? "
                "ORDER BY version DESC LIMIT 1",
                (name,),
            ).fetchone()
        return Block(row[0], row[1], row[2], row[3], row[4], clean_origin(row[5])) if row else None

    def block_versions(self, name: str, limit: int = 20) -> list[Block]:
        with self.store._lock:
            rows = self.store._db.execute(
                "SELECT name, version, text, ts, reason, origin FROM core_blocks WHERE name=? "
                "ORDER BY version DESC LIMIT ?",
                (name, limit),
            ).fetchall()
        return [Block(r[0], r[1], r[2], r[3], r[4], clean_origin(r[5])) for r in rows]

    def set_block(self, name: str, text: str, *, reason: str = "", now: float | None = None,
                  origin: str = OWNER) -> int:
        now = time.time() if now is None else now
        with self.store._tx() as db:
            row = db.execute("SELECT COALESCE(MAX(version), 0) FROM core_blocks WHERE name=?", (name,)).fetchone()
            version = int(row[0]) + 1
            db.execute("INSERT INTO core_blocks(name, version, text, ts, reason, origin) VALUES (?,?,?,?,?,?)",
                       (name, version, text.strip(), now, reason, clean_origin(origin)))
        return version

    def rollback_block(self, name: str, version: int) -> int | None:
        """Make ``version`` current again by copying it as a new version (history stays linear)."""
        with self.store._lock:
            row = self.store._db.execute("SELECT text, origin FROM core_blocks WHERE name=? AND version=?",
                                         (name, version)).fetchone()
        if row is None:
            return None
        return self.set_block(name, row[0], reason=f"rollback to v{version}", origin=row[1])

    def origin_counts(self) -> dict[str, dict[str, int]]:
        with self.store._lock:
            db = self.store._db
            return {
                "facts": {clean_origin(r[0]): int(r[1]) for r in db.execute(
                    "SELECT origin, COUNT(*) FROM facts WHERE valid_until IS NULL GROUP BY origin")},
                "core_blocks": {clean_origin(r[0]): int(r[1]) for r in db.execute(
                    "SELECT origin, COUNT(*) FROM core_blocks GROUP BY origin")},
            }

    def stats(self) -> dict[str, int]:
        with self.store._lock:
            db = self.store._db
            return {
                "facts_current": db.execute("SELECT COUNT(*) FROM facts WHERE valid_until IS NULL").fetchone()[0],
                "facts_total": db.execute("SELECT COUNT(*) FROM facts").fetchone()[0],
                "core_blocks": db.execute("SELECT COUNT(DISTINCT name) FROM core_blocks").fetchone()[0],
            }
