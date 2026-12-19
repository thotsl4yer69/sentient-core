"""What the harness keeps between turns: notes, timers, skills, background jobs, talk summaries,
pending confirmations, download watches (sc/requests.py), the actions log, the
open-loops store and the heartbeat's persisted state (sc/agency.py, Phase 4;
Phase 7 writers are on every path — see sc/selfmodel.py for the actor list).

Shares MemoryStore's connection and lock, like sc/learn.py. Every table is CREATE ... IF NOT EXISTS
and the schema version is unchanged, so an older build opens the same database (a code rollback
without restoring the database keeps working; the older build just ignores these tables).

Privacy follows memory.py: a note, timer or job belongs to the person who made it, and is visible to a
session only when that person is in it. Skills hold no personal content (tool steps and a "when" line),
so they're shared; Jack can list and delete them.

Provenance (Phase 5): notes, jobs, skills and talk summaries carry ``origin`` — the
origin of the turn/job they came from — alongside a note's ``source`` kind
(asked|research|download), so recall can say "you told me", "I researched this" or
"from your notes" honestly. ``test``/``unknown`` origins write nothing here either.
Columns are additive; older rows read ``unknown``. Back up the DB before deploying.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
from dataclasses import dataclass

import numpy as np

from sc.memory import MemoryStore, Session
from sc.memory_gate import OWNER, UNKNOWN, accept, clean_origin

logger = logging.getLogger("sc.workspace")

NOTE_MAX = 600
SKILL_DUPLICATE = 0.90

_SCHEMA = """
CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY,
    owner TEXT NOT NULL,
    text TEXT NOT NULL,
    ts REAL NOT NULL,
    source TEXT NOT NULL DEFAULT 'asked',     -- asked | research
    deleted REAL
);
CREATE TABLE IF NOT EXISTS timers (
    id INTEGER PRIMARY KEY,
    owner TEXT NOT NULL,
    label TEXT NOT NULL,
    due REAL NOT NULL,
    created REAL NOT NULL,
    fired REAL,
    cancelled REAL
);
CREATE INDEX IF NOT EXISTS timers_due ON timers(fired, cancelled, due);
CREATE TABLE IF NOT EXISTS skills (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    applies TEXT NOT NULL,          -- when it applies, in plain words
    steps TEXT NOT NULL,            -- the tool steps that worked, in plain words
    tools TEXT NOT NULL,            -- JSON list of tool names in order
    ts REAL NOT NULL,
    uses INTEGER NOT NULL DEFAULT 0,
    wins INTEGER NOT NULL DEFAULT 0,
    last_used REAL,
    retired REAL,
    retired_why TEXT NOT NULL DEFAULT '',
    embedding BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,             -- skill | summary | research | index
    owner TEXT NOT NULL DEFAULT '',
    payload TEXT NOT NULL,          -- JSON
    status TEXT NOT NULL DEFAULT 'queued',   -- queued | done | failed
    attempts INTEGER NOT NULL DEFAULT 0,
    result TEXT NOT NULL DEFAULT '',
    created REAL NOT NULL,
    updated REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS jobs_queue ON jobs(status, id);
CREATE TABLE IF NOT EXISTS pending_actions (
    id INTEGER PRIMARY KEY,
    person TEXT NOT NULL,
    task TEXT NOT NULL,             -- request_confirm | request_choice | request_play
    args TEXT NOT NULL,             -- JSON
    prompt TEXT NOT NULL,           -- what she asked, echoed back on a re-ask
    created REAL NOT NULL,
    expires REAL NOT NULL,
    resolved REAL,
    resolution TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS pending_person ON pending_actions(person, resolved, expires);
CREATE TABLE IF NOT EXISTS request_watches (
    id INTEGER PRIMARY KEY,
    owner TEXT NOT NULL,
    kind TEXT NOT NULL,             -- movie | series
    arr_id INTEGER NOT NULL,        -- id in Radarr/Sonarr
    title TEXT NOT NULL,
    year INTEGER,
    season INTEGER,                 -- series: the season watched; NULL = any
    room TEXT NOT NULL DEFAULT 'lounge',
    state TEXT NOT NULL DEFAULT 'searching',  -- searching|downloading|verifying|ready|failed|...
    progress REAL NOT NULL DEFAULT 0,
    size_bytes INTEGER,
    created REAL NOT NULL,
    deadline REAL NOT NULL,
    next_check REAL NOT NULL,
    last_check REAL,
    failures INTEGER NOT NULL DEFAULT 0,
    warn_polls INTEGER NOT NULL DEFAULT 0,
    stall_since REAL,
    verify_since REAL,
    notified REAL,                  -- set when the one terminal notice is claimed
    result TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS watches_due ON request_watches(notified, next_check);
CREATE TABLE IF NOT EXISTS talk_summaries (
    session_id TEXT PRIMARY KEY,
    upto INTEGER NOT NULL,          -- last message id folded into the summary
    text TEXT NOT NULL,
    ts REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS actions (
    id INTEGER PRIMARY KEY,
    ts REAL NOT NULL,
    actor TEXT NOT NULL,            -- rule|decide|heartbeat|tool|task|job|watcher|clock (sc/selfmodel.py)
    person TEXT NOT NULL DEFAULT '',-- who it was for / who asked; heartbeat rows belong to the owner
    intent TEXT NOT NULL DEFAULT '',-- what prompted it, in plain words
    task TEXT NOT NULL DEFAULT '',  -- tool/task id, e.g. pause:media_player.mami_minutes_tv, or say
    entity TEXT NOT NULL DEFAULT '',
    result TEXT NOT NULL DEFAULT '',-- what actually happened, incl. refusals and unconfirmed sends
    why TEXT NOT NULL DEFAULT '',   -- the chooser's one-line reason, when there was one
    notice_id TEXT                  -- sc/cortana/notice correlation, when a notice was published
);
CREATE INDEX IF NOT EXISTS actions_ts ON actions(ts);
CREATE INDEX IF NOT EXISTS actions_person ON actions(person, ts);
CREATE TABLE IF NOT EXISTS open_loops_store (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,             -- download | promise | follow_up
    person TEXT NOT NULL DEFAULT '',-- whose loop it is; visible to them and the owner
    text TEXT NOT NULL,             -- plain words, for prompts and answers
    due REAL,                       -- when it comes due, if it has a time
    state TEXT NOT NULL DEFAULT 'open',  -- open | done | dropped
    ref TEXT NOT NULL DEFAULT '',   -- watch:<id> | job:<id> | timer:<id>, for closing
    created REAL NOT NULL,
    updated REAL NOT NULL,
    closed REAL
);
CREATE INDEX IF NOT EXISTS open_loops_open ON open_loops_store(state, due);
CREATE TABLE IF NOT EXISTS heartbeat_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    day TEXT NOT NULL DEFAULT '',   -- local YYYY-MM-DD the count/said/acted belong to
    count INTEGER NOT NULL DEFAULT 0,
    said TEXT NOT NULL DEFAULT '[]',   -- JSON list: messages + "(did) ..." lines, for dedupe
    acted TEXT NOT NULL DEFAULT '[]',  -- JSON list: tool ids already run today, for dedupe
    last_ts REAL NOT NULL DEFAULT 0
);
"""

_FTS = "CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5(text, tokenize='porter unicode61')"

_STOP = frozenset({"the", "and", "you", "what", "did", "was", "were", "for", "that", "this", "with", "have",
                   "about", "when", "note", "notes", "find", "my", "can", "could", "would", "any", "there",
                   "does", "our", "your", "saved", "save", "wrote", "write", "down"})


def fts_query(text: str) -> str:
    words = [w for w in re.findall(r"[a-z0-9]{3,}", text.lower()) if w not in _STOP][:8]
    return " OR ".join(f'"{w}"' for w in words)


@dataclass(frozen=True)
class Note:
    id: int
    owner: str
    text: str
    ts: float
    source: str
    origin: str = UNKNOWN


@dataclass(frozen=True)
class Timer:
    id: int
    owner: str
    label: str
    due: float
    created: float


@dataclass(frozen=True)
class Skill:
    id: int
    name: str
    applies: str
    steps: str
    tools: tuple[str, ...]
    uses: int
    wins: int
    score: float = 0.0


@dataclass(frozen=True)
class PendingAction:
    id: int
    person: str
    task: str
    args: dict
    prompt: str
    created: float
    expires: float


@dataclass(frozen=True)
class Watch:
    id: int
    owner: str
    kind: str
    arr_id: int
    title: str
    year: int | None
    season: int | None
    room: str
    state: str
    progress: float
    size_bytes: int | None
    created: float
    deadline: float
    next_check: float
    failures: int
    warn_polls: int
    stall_since: float | None
    verify_since: float | None

    def label(self) -> str:
        return f"{self.title} ({self.year})" if self.year else self.title


_WATCH_COLS = ("id, owner, kind, arr_id, title, year, season, room, state, progress, size_bytes, "
               "created, deadline, next_check, failures, warn_polls, stall_since, verify_since")


@dataclass(frozen=True)
class ActionRecord:
    id: int
    ts: float
    actor: str
    person: str
    intent: str
    task: str
    entity: str
    result: str
    why: str


@dataclass(frozen=True)
class OpenLoop:
    id: int
    kind: str
    person: str
    text: str
    due: float | None
    state: str
    ref: str
    created: float


@dataclass(frozen=True)
class HeartbeatRecord:
    day: str
    count: int
    said: tuple[str, ...]
    acted: tuple[str, ...]
    last_ts: float


@dataclass(frozen=True)
class Job:
    id: int
    kind: str
    owner: str
    payload: dict
    attempts: int
    origin: str = UNKNOWN


class WorkStore:
    def __init__(self, store: MemoryStore):
        self.store = store
        self.encoder = store.encoder
        with store._lock:
            store._db.executescript(_SCHEMA)
            for table in ("notes", "jobs", "skills", "talk_summaries"):  # additive only
                cols = {r[1] for r in store._db.execute(f"PRAGMA table_info({table})")}
                if cols and "origin" not in cols:
                    store._db.execute(
                        f"ALTER TABLE {table} ADD COLUMN origin TEXT NOT NULL DEFAULT 'unknown'")
            try:
                store._db.execute(_FTS)
                self.fts = True
            except sqlite3.OperationalError:
                self.fts = False
                logger.warning("SQLite has no FTS5: note search falls back to LIKE")
        self._skill_ids: list[int] = []
        self._skill_vecs = np.zeros((0, 384), dtype=np.float32)
        self._load_skills()

    def _vec(self, text: str) -> np.ndarray:
        return np.asarray(self.encoder.encode(text.strip()), dtype=np.float32)

    # ── notes ─────────────────────────────────────────────────────────────
    def add_note(self, owner: str, text: str, *, source: str = "asked", now: float | None = None,
                 origin: str = OWNER) -> int:
        if not accept(origin):
            raise ValueError(f"notes are not kept from {clean_origin(origin)!r} turns")
        text = " ".join(text.split())[:NOTE_MAX]
        if not text:
            raise ValueError("empty note")
        now = time.time() if now is None else now
        with self.store._tx() as db:
            nid = db.execute("INSERT INTO notes(owner, text, ts, source, origin) VALUES (?, ?, ?, ?, ?)",
                             (owner, text, now, source, clean_origin(origin))).lastrowid
            if self.fts:
                db.execute("INSERT INTO notes_fts(rowid, text) VALUES (?, ?)", (nid, text))
        return int(nid)

    def find_notes(self, session: Session, query: str, *, k: int = 5) -> list[Note]:
        owners = tuple(session.participants)
        marks = ",".join("?" * len(owners))
        q = fts_query(query)
        with self.store._lock:
            db = self.store._db
            if q and self.fts:
                try:
                    rows = db.execute(
                        f"SELECT n.id, n.owner, n.text, n.ts, n.source, n.origin FROM notes_fts f JOIN notes n ON n.id=f.rowid "
                        f"WHERE notes_fts MATCH ? AND n.deleted IS NULL AND n.owner IN ({marks}) "
                        f"ORDER BY bm25(notes_fts) LIMIT ?", (q, *owners, k)).fetchall()
                except sqlite3.OperationalError:
                    rows = []
            elif q:
                like = [f"%{w.strip(chr(34))}%" for w in q.split(" OR ")]
                cond = " OR ".join("text LIKE ?" for _ in like)
                rows = db.execute(
                    f"SELECT id, owner, text, ts, source, origin FROM notes WHERE deleted IS NULL AND owner IN ({marks}) "
                    f"AND ({cond}) ORDER BY id DESC LIMIT ?", (*owners, *like, k)).fetchall()
            else:
                rows = db.execute(
                    f"SELECT id, owner, text, ts, source, origin FROM notes WHERE deleted IS NULL AND owner IN ({marks}) "
                    f"ORDER BY id DESC LIMIT ?", (*owners, k)).fetchall()
        return [Note(r[0], r[1], r[2], r[3], r[4], clean_origin(r[5])) for r in rows]

    def recent_notes(self, session: Session, *, k: int = 5) -> list[Note]:
        return self.find_notes(session, "", k=k)

    def delete_note(self, note_id: int, *, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        with self.store._tx() as db:
            cur = db.execute("UPDATE notes SET deleted=? WHERE id=? AND deleted IS NULL", (now, note_id))
            if cur.rowcount and self.fts:
                db.execute("DELETE FROM notes_fts WHERE rowid=?", (note_id,))
            return bool(cur.rowcount)

    # ── timers ────────────────────────────────────────────────────────────
    def add_timer(self, owner: str, label: str, due: float, *, now: float | None = None) -> int:
        now = time.time() if now is None else now
        with self.store._tx() as db:
            return int(db.execute("INSERT INTO timers(owner, label, due, created) VALUES (?, ?, ?, ?)",
                                  (owner, " ".join(label.split())[:120] or "timer", due, now)).lastrowid)

    def timers(self, session: Session) -> list[Timer]:
        owners = tuple(session.participants)
        marks = ",".join("?" * len(owners))
        with self.store._lock:
            rows = self.store._db.execute(
                f"SELECT id, owner, label, due, created FROM timers WHERE fired IS NULL AND cancelled IS NULL "
                f"AND owner IN ({marks}) ORDER BY due", owners).fetchall()
        return [Timer(*r) for r in rows]

    def cancel_timer(self, session: Session, label: str, *, now: float | None = None) -> list[Timer]:
        """Cancel the timers whose label matches (all of them for an empty label or 'all')."""
        now = time.time() if now is None else now
        live = self.timers(session)
        want = label.strip().lower()
        if want and want not in ("all", "every", "everything"):
            hit = [t for t in live if want in t.label.lower() or t.label.lower() in want]
            live = hit if hit else (live if len(live) == 1 else [])
        with self.store._tx() as db:
            for t in live:
                db.execute("UPDATE timers SET cancelled=? WHERE id=?", (now, t.id))
        return live

    def due_timers(self, now: float) -> list[Timer]:
        with self.store._lock:
            rows = self.store._db.execute(
                "SELECT id, owner, label, due, created FROM timers WHERE fired IS NULL AND cancelled IS NULL "
                "AND due<=? ORDER BY due", (now,)).fetchall()
        return [Timer(*r) for r in rows]

    def next_due(self) -> float | None:
        with self.store._lock:
            row = self.store._db.execute(
                "SELECT MIN(due) FROM timers WHERE fired IS NULL AND cancelled IS NULL").fetchone()
        return None if row is None or row[0] is None else float(row[0])

    def mark_fired(self, timer_id: int, now: float) -> None:
        with self.store._tx() as db:
            db.execute("UPDATE timers SET fired=? WHERE id=?", (now, timer_id))

    # ── skills ────────────────────────────────────────────────────────────
    def _load_skills(self) -> None:
        with self.store._lock:
            rows = self.store._db.execute(
                "SELECT id, embedding FROM skills WHERE retired IS NULL ORDER BY id").fetchall()
        self._skill_ids = [r[0] for r in rows]
        self._skill_vecs = (np.stack([np.frombuffer(r[1], dtype=np.float32) for r in rows])
                            if rows else np.zeros((0, 384), dtype=np.float32))

    def add_skill(self, name: str, applies: str, steps: str, tools: list[str], *, now: float | None = None,
                  origin: str = OWNER) -> int:
        """Store a skill; a near-duplicate of a live one replaces it (the old one is retired)."""
        now = time.time() if now is None else now
        name, applies, steps = (" ".join(x.split()) for x in (name[:60], applies[:160], steps[:300]))
        vec = self._vec(applies)
        dup = None
        if self._skill_ids:
            sims = self._skill_vecs @ vec
            best = int(np.argmax(sims))
            if float(sims[best]) >= SKILL_DUPLICATE:
                dup = self._skill_ids[best]
        with self.store._tx() as db:
            sid = int(db.execute(
                "INSERT INTO skills(name, applies, steps, tools, ts, embedding, origin) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (name, applies, steps, json.dumps(tools), now, vec.tobytes(), clean_origin(origin))).lastrowid)
            if dup is not None:
                db.execute("UPDATE skills SET retired=?, retired_why='replaced' WHERE id=?", (now, dup))
        self._load_skills()
        return sid

    def skills(self, *, include_retired: bool = False) -> list[Skill]:
        where = "" if include_retired else "WHERE retired IS NULL"
        with self.store._lock:
            rows = self.store._db.execute(
                f"SELECT id, name, applies, steps, tools, uses, wins FROM skills {where} ORDER BY id DESC").fetchall()
        return [Skill(r[0], r[1], r[2], r[3], tuple(json.loads(r[4])), r[5], r[6]) for r in rows]

    def match_skill(self, text: str, *, min_score: float = 0.5) -> Skill | None:
        if not self._skill_ids or not text.strip():
            return None
        sims = self._skill_vecs @ self._vec(text)
        best = int(np.argmax(sims))
        if float(sims[best]) < min_score:
            return None
        sid = self._skill_ids[best]
        with self.store._lock:
            r = self.store._db.execute(
                "SELECT id, name, applies, steps, tools, uses, wins FROM skills WHERE id=?", (sid,)).fetchone()
        return None if r is None else Skill(r[0], r[1], r[2], r[3], tuple(json.loads(r[4])), r[5], r[6],
                                            float(sims[best]))

    def used_skill(self, skill_id: int, won: bool, *, now: float | None = None) -> None:
        """Count a use; a skill that keeps failing (3+ uses, under a third wins) is retired."""
        now = time.time() if now is None else now
        with self.store._tx() as db:
            db.execute("UPDATE skills SET uses=uses+1, wins=wins+?, last_used=? WHERE id=?",
                       (1 if won else 0, now, skill_id))
            row = db.execute("SELECT uses, wins FROM skills WHERE id=?", (skill_id,)).fetchone()
            if row and row[0] >= 3 and row[1] * 3 < row[0]:
                db.execute("UPDATE skills SET retired=?, retired_why='kept failing' WHERE id=? AND retired IS NULL",
                           (now, skill_id))
        self._load_skills()

    def delete_skill(self, skill_id: int, *, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        with self.store._tx() as db:
            cur = db.execute("UPDATE skills SET retired=?, retired_why='deleted by owner' "
                             "WHERE id=? AND retired IS NULL", (now, skill_id))
        self._load_skills()
        return bool(cur.rowcount)

    # ── jobs ──────────────────────────────────────────────────────────────
    def add_job(self, kind: str, payload: dict, *, owner: str = "", now: float | None = None,
                unique: str | None = None, origin: str = OWNER) -> int | None:
        """Queue a job. With ``unique``, nothing is queued if a queued job of this kind has that key.
        Test/unknown turns queue nothing (returns None), so a test can't leave work behind."""
        if not accept(origin):
            return None
        now = time.time() if now is None else now
        body = json.dumps({**payload, **({"_key": unique} if unique else {})})
        with self.store._tx() as db:
            if unique is not None:
                for (p,) in db.execute("SELECT payload FROM jobs WHERE kind=? AND status='queued'", (kind,)):
                    if json.loads(p).get("_key") == unique:
                        return None
            return int(db.execute(
                "INSERT INTO jobs(kind, owner, payload, created, updated, origin) VALUES (?, ?, ?, ?, ?, ?)",
                (kind, owner, body, now, now, clean_origin(origin))).lastrowid)

    def next_job(self) -> Job | None:
        with self.store._lock:
            r = self.store._db.execute(
                "SELECT id, kind, owner, payload, attempts, origin FROM jobs WHERE status='queued' "
                "ORDER BY id LIMIT 1"
            ).fetchone()
        return None if r is None else Job(r[0], r[1], r[2], json.loads(r[3]), r[4], clean_origin(r[5]))

    def finish_job(self, job_id: int, result: str = "", *, failed: bool = False, retry: bool = False,
                   now: float | None = None) -> None:
        now = time.time() if now is None else now
        with self.store._tx() as db:
            if retry:
                db.execute("UPDATE jobs SET attempts=attempts+1, updated=?, "
                           "status=CASE WHEN attempts+1>=3 THEN 'failed' ELSE 'queued' END WHERE id=?", (now, job_id))
            else:
                db.execute("UPDATE jobs SET status=?, result=?, updated=?, attempts=attempts+1 WHERE id=?",
                           ("failed" if failed else "done", result[:2000], now, job_id))

    def jobs(self, *, limit: int = 50) -> list[dict]:
        with self.store._lock:
            rows = self.store._db.execute(
                "SELECT id, kind, owner, status, attempts, result, created, updated, origin FROM jobs "
                "ORDER BY id DESC LIMIT ?",
                (limit,)).fetchall()
        keys = ("id", "kind", "owner", "status", "attempts", "result", "created", "updated", "origin")
        return [dict(zip(keys, r)) for r in rows]

    # ── talk summaries ────────────────────────────────────────────────────
    def summary(self, session_id: str) -> tuple[int, str] | None:
        with self.store._lock:
            r = self.store._db.execute("SELECT upto, text FROM talk_summaries WHERE session_id=?",
                                       (session_id,)).fetchone()
        return None if r is None else (int(r[0]), r[1])

    def set_summary(self, session_id: str, upto: int, text: str, *, now: float | None = None,
                    origin: str = UNKNOWN) -> None:
        now = time.time() if now is None else now
        with self.store._tx() as db:
            db.execute("INSERT INTO talk_summaries(session_id, upto, text, ts, origin) VALUES (?, ?, ?, ?, ?) "
                       "ON CONFLICT(session_id) DO UPDATE SET upto=excluded.upto, text=excluded.text, "
                       "ts=excluded.ts, origin=excluded.origin",
                       (session_id, upto, " ".join(text.split())[:700], now, clean_origin(origin)))

    # ── pending actions (confirm-first tasks, sc/requests.py) ─────────────
    def add_pending(self, person: str, task: str, args: dict, prompt: str, *, expires: float,
                    now: float | None = None) -> int:
        """One live pending action per person: a new ask replaces the old one."""
        now = time.time() if now is None else now
        with self.store._tx() as db:
            db.execute("UPDATE pending_actions SET resolved=?, resolution='replaced' "
                       "WHERE person=? AND resolved IS NULL", (now, person))
            return int(db.execute(
                "INSERT INTO pending_actions(person, task, args, prompt, created, expires) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (person, task, json.dumps(args), prompt[:600], now, expires)).lastrowid)

    def live_pending(self, person: str, *, now: float | None = None) -> PendingAction | None:
        now = time.time() if now is None else now
        with self.store._lock:
            r = self.store._db.execute(
                "SELECT id, person, task, args, prompt, created, expires FROM pending_actions "
                "WHERE person=? AND resolved IS NULL AND expires>? ORDER BY id DESC LIMIT 1",
                (person, now)).fetchone()
        return None if r is None else PendingAction(r[0], r[1], r[2], json.loads(r[3]), r[4], r[5], r[6])

    def recently_expired_pending(self, person: str, *, now: float | None = None,
                                 within_s: float = 3600.0) -> PendingAction | None:
        """A confirmation that expired unresolved, so a late 'yes' gets an honest
        'that expired' instead of being treated as small talk."""
        now = time.time() if now is None else now
        with self.store._lock:
            r = self.store._db.execute(
                "SELECT id, person, task, args, prompt, created, expires FROM pending_actions "
                "WHERE person=? AND resolved IS NULL AND expires<=? AND expires>? "
                "ORDER BY id DESC LIMIT 1", (person, now, now - within_s)).fetchone()
        return None if r is None else PendingAction(r[0], r[1], r[2], json.loads(r[3]), r[4], r[5], r[6])

    def resolve_pending(self, pending_id: int, resolution: str, *, now: float | None = None) -> bool:
        """Claim a pending action exactly once; False if it was already resolved."""
        now = time.time() if now is None else now
        with self.store._tx() as db:
            cur = db.execute("UPDATE pending_actions SET resolved=?, resolution=? "
                             "WHERE id=? AND resolved IS NULL", (now, resolution[:120], pending_id))
            return bool(cur.rowcount)

    # ── download watches (sc/requests.py) ─────────────────────────────────
    def add_watch(self, *, owner: str, kind: str, arr_id: int, title: str, year: int | None,
                  season: int | None, room: str, now: float, deadline: float,
                  next_check: float) -> int:
        label = f"{title} ({year})" if year else title
        with self.store._tx() as db:
            watch_id = int(db.execute(
                "INSERT INTO request_watches(owner, kind, arr_id, title, year, season, room, "
                "created, deadline, next_check) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (owner, kind, arr_id, title, year, season, room, now, deadline, next_check)).lastrowid)
            # The watch is also an open loop (Phase 7): a promise to announce
            # it, closed by claim_watch_notice when the terminal notice goes.
            db.execute(
                "INSERT INTO open_loops_store(kind, person, text, due, ref, created, updated) "
                "VALUES ('download', ?, ?, ?, ?, ?, ?)",
                (owner.lower(), f"Download {label} and announce it in the {room}",
                 deadline, f"watch:{watch_id}", now, now))
            return watch_id

    def due_watches(self, *, now: float) -> list[Watch]:
        with self.store._lock:
            rows = self.store._db.execute(
                f"SELECT {_WATCH_COLS} FROM request_watches WHERE notified IS NULL AND next_check<=? "
                "ORDER BY next_check", (now,)).fetchall()
        return [Watch(*r) for r in rows]

    def live_watches(self, owner: str) -> list[Watch]:
        with self.store._lock:
            rows = self.store._db.execute(
                f"SELECT {_WATCH_COLS} FROM request_watches WHERE notified IS NULL AND owner=? "
                "ORDER BY created", (owner,)).fetchall()
        return [Watch(*r) for r in rows]

    def update_watch(self, watch_id: int, *, state: str, progress: float | None = None,
                     size_bytes: int | None = None, failures: int | None = None,
                     warn_polls: int | None = None, stall_since: float | None = None,
                     verify_since: float | None = None, next_check: float,
                     last_check: float) -> None:
        sets = ["state=?", "next_check=?", "last_check=?"]
        values: list = [state, next_check, last_check]
        for column, value in (("progress", progress), ("size_bytes", size_bytes),
                              ("failures", failures), ("warn_polls", warn_polls),
                              ("stall_since", stall_since), ("verify_since", verify_since)):
            if value is not None:
                sets.append(f"{column}=?")
                values.append(value)
        with self.store._tx() as db:
            db.execute(f"UPDATE request_watches SET {', '.join(sets)} WHERE id=? AND notified IS NULL",
                       (*values, watch_id))

    def claim_watch_notice(self, watch_id: int, *, state: str, result: str, now: float) -> bool:
        """Claim the one terminal notice for a watch. The claim is the UPDATE: only
        the caller that flips notified from NULL may publish, so restarts and racing
        polls cannot announce twice."""
        with self.store._tx() as db:
            cur = db.execute("UPDATE request_watches SET state=?, result=?, notified=?, last_check=? "
                             "WHERE id=? AND notified IS NULL",
                             (state, result[:600], now, now, watch_id))
            if cur.rowcount:  # the promise is kept (or honestly failed): close the loop
                db.execute("UPDATE open_loops_store SET state='done', closed=?, updated=? "
                           "WHERE ref=? AND state='open'", (now, now, f"watch:{watch_id}"))
            return bool(cur.rowcount)


    # ── actions log (writers on every path: sc/selfmodel.py) ──────────────
    def log_action(self, *, actor: str, person: str = "", intent: str = "", task: str = "",
                   entity: str = "", result: str = "", why: str = "",
                   notice_id: str | None = None, now: float | None = None,
                   retention_days: float = 90.0) -> int:
        """Record one thing she did (or refused), so "why did you do that?" has an
        answer grounded in a record, not the model's memory of itself. Kept
        ``retention_days`` (default 90, config ``actions_retention_days``);
        pruning rides along with each insert."""
        now = time.time() if now is None else now
        clean = lambda text, cap: " ".join(str(text).split())[:cap]
        with self.store._tx() as db:
            aid = db.execute(
                "INSERT INTO actions(ts, actor, person, intent, task, entity, result, why, notice_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (now, clean(actor, 40), clean(person, 60).lower(), clean(intent, 300),
                 clean(task, 160), clean(entity, 160), clean(result, 600), clean(why, 200),
                 notice_id)).lastrowid
            db.execute("DELETE FROM actions WHERE ts<?", (now - max(1.0, retention_days) * 86400,))
            return int(aid)

    def recent_actions(self, *, person: str, owner: str = "", limit: int = 8,
                       since: float | None = None) -> list[ActionRecord]:
        """Newest first. The owner sees every action; anyone else sees only actions
        that were for them (a decide they prompted), never another person's."""
        person, owner = person.lower(), owner.lower()
        where, args = [], []
        if not owner or person != owner:
            where.append("person=?")
            args.append(person)
        if since is not None:
            where.append("ts>=?")
            args.append(since)
        clause = ("WHERE " + " AND ".join(where)) if where else ""
        with self.store._lock:
            rows = self.store._db.execute(
                f"SELECT id, ts, actor, person, intent, task, entity, result, why FROM actions "
                f"{clause} ORDER BY ts DESC, id DESC LIMIT ?", (*args, max(1, limit))).fetchall()
        return [ActionRecord(*r) for r in rows]

    # ── heartbeat state (cap + dedupe survive a restart) ──────────────────
    def heartbeat_state(self) -> HeartbeatRecord:
        with self.store._lock:
            r = self.store._db.execute(
                "SELECT day, count, said, acted, last_ts FROM heartbeat_state WHERE id=1").fetchone()
        if r is None:
            return HeartbeatRecord("", 0, (), (), 0.0)
        try:
            said = tuple(str(x) for x in json.loads(r[2]))
            acted = tuple(str(x) for x in json.loads(r[3]))
        except (TypeError, ValueError):
            said, acted = (), ()
        return HeartbeatRecord(r[0], int(r[1]), said, acted, float(r[4]))

    def save_heartbeat_state(self, *, day: str, count: int, said: list[str], acted: list[str],
                             last_ts: float) -> None:
        with self.store._tx() as db:
            db.execute(
                "INSERT INTO heartbeat_state(id, day, count, said, acted, last_ts) VALUES (1, ?, ?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET day=excluded.day, count=excluded.count, "
                "said=excluded.said, acted=excluded.acted, last_ts=excluded.last_ts",
                (day, int(count), json.dumps(list(said)[-12:]), json.dumps(list(acted)[-12:]),
                 float(last_ts)))

    # ── open-loops store: promises and follow-ups (Phase 7) ──────────────
    def add_open_loop(self, kind: str, person: str, text: str, *, due: float | None = None,
                      ref: str = "", now: float | None = None) -> int:
        """Record a promise: a download to announce (written by add_watch), an
        explicit "remind me about / follow up on" (sc/brain.py), research to
        report back (the later tool). ``ref`` (watch:/job:/timer:<id>) is how
        the finisher closes it."""
        now = time.time() if now is None else now
        with self.store._tx() as db:
            return int(db.execute(
                "INSERT INTO open_loops_store(kind, person, text, due, ref, created, updated) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (kind[:40], person.lower(), " ".join(str(text).split())[:300], due,
                 ref[:80], now, now)).lastrowid)

    def close_open_loop(self, *, ref: str = "", loop_id: int | None = None,
                        state: str = "done", now: float | None = None) -> bool:
        now = time.time() if now is None else now
        with self.store._tx() as db:
            if loop_id is not None:
                cur = db.execute("UPDATE open_loops_store SET state=?, closed=?, updated=? "
                                 "WHERE id=? AND state='open'", (state, now, now, loop_id))
            elif ref:
                cur = db.execute("UPDATE open_loops_store SET state=?, closed=?, updated=? "
                                 "WHERE ref=? AND state='open'", (state, now, now, ref))
            else:
                return False
            return bool(cur.rowcount)

    def open_loop_rows(self, *, person: str = "", owner: str = "",
                       limit: int = 20) -> list[OpenLoop]:
        """Open loops, soonest due first (undated last). Privacy: the owner
        sees all; anyone else only their own — pass both to scope it."""
        where, args = ["state='open'"], []
        if person and person.lower() != owner.lower():
            where.append("person=?")
            args.append(person.lower())
        with self.store._lock:
            rows = self.store._db.execute(
                "SELECT id, kind, person, text, due, state, ref, created FROM open_loops_store "
                f"WHERE {' AND '.join(where)} ORDER BY due IS NULL, due, created LIMIT ?",
                (*args, max(1, limit))).fetchall()
        return [OpenLoop(*r) for r in rows]

    # ── open loops for the heartbeat prompt ───────────────────────────────
    def open_loops(self, *, now: float) -> dict[str, list[dict]]:
        """What is still in flight, in plain dicts for sc/agency.py and
        sc/selfmodel.py to render: timers due within a day (or overdue),
        downloads running or finished in the last day, research queued or
        finished in the last day, live pending confirmations, and open
        promises/follow-ups due within a day (or undated). Callers apply the
        privacy filter for conversation; the heartbeat prompt carries owner
        names only, as before, and no memories/facts."""
        with self.store._lock:
            db = self.store._db
            timers = db.execute(
                "SELECT owner, label, due FROM timers WHERE fired IS NULL AND cancelled IS NULL "
                "AND due<=? ORDER BY due LIMIT 5", (now + 86400,)).fetchall()
            live = db.execute(
                "SELECT owner, kind, title, year, state, progress, room FROM request_watches "
                "WHERE notified IS NULL ORDER BY created LIMIT 5").fetchall()
            finished = db.execute(
                "SELECT owner, kind, title, year, state, result, notified, room FROM request_watches "
                "WHERE notified IS NOT NULL AND notified>=? ORDER BY notified DESC LIMIT 3",
                (now - 86400,)).fetchall()
            confirms = db.execute(
                "SELECT person, task, prompt, expires FROM pending_actions "
                "WHERE resolved IS NULL AND expires>? ORDER BY expires LIMIT 5",
                (now,)).fetchall()
            promises = db.execute(
                "SELECT id, kind, person, text, due, ref FROM open_loops_store "
                "WHERE state='open' AND kind!='download' AND (due IS NULL OR due<=?) "
                "ORDER BY due IS NULL, due LIMIT 5", (now + 86400,)).fetchall()
            research = db.execute(
                "SELECT owner, payload, status, result, updated FROM jobs WHERE kind='research' "
                "AND (status='queued' OR (status='done' AND updated>=?)) "
                "ORDER BY updated DESC LIMIT 4", (now - 86400,)).fetchall()
        loops: dict[str, list[dict]] = {
            "timers": [{"owner": r[0], "label": r[1], "due": r[2]} for r in timers],
            "downloads": [{"owner": r[0], "kind": r[1], "title": r[2], "year": r[3],
                           "state": r[4], "progress": r[5], "room": r[6], "finished": None}
                          for r in live]
            + [{"owner": r[0], "kind": r[1], "title": r[2], "year": r[3], "state": r[4],
                "result": r[5], "finished": r[6], "room": r[7]} for r in finished],
            "research": [],
            "confirms": [{"person": r[0], "task": r[1], "prompt": r[2], "expires": r[3]}
                         for r in confirms],
            "promises": [{"id": r[0], "kind": r[1], "person": r[2], "text": r[3],
                          "due": r[4], "ref": r[5]} for r in promises],
        }
        for owner, payload, status, result, updated in research:
            try:
                task = str(json.loads(payload).get("task", ""))
            except (TypeError, ValueError, AttributeError):
                task = ""
            loops["research"].append({"owner": owner, "task": task[:120], "status": status,
                                       "result": " ".join(str(result).split())[:200],
                                       "updated": updated})
        return loops

    def origin_counts(self) -> dict[str, dict[str, int]]:
        with self.store._lock:
            db = self.store._db
            return {
                "notes": {clean_origin(r[0]): int(r[1]) for r in db.execute(
                    "SELECT origin, COUNT(*) FROM notes WHERE deleted IS NULL GROUP BY origin")},
                "jobs": {clean_origin(r[0]): int(r[1]) for r in db.execute(
                    "SELECT origin, COUNT(*) FROM jobs GROUP BY origin")},
            }

    def stats(self) -> dict[str, int]:
        with self.store._lock:
            db = self.store._db
            return {
                "notes": db.execute("SELECT COUNT(*) FROM notes WHERE deleted IS NULL").fetchone()[0],
                "timers": db.execute("SELECT COUNT(*) FROM timers WHERE fired IS NULL AND cancelled IS NULL")
                .fetchone()[0],
                "skills": db.execute("SELECT COUNT(*) FROM skills WHERE retired IS NULL").fetchone()[0],
                "jobs_queued": db.execute("SELECT COUNT(*) FROM jobs WHERE status='queued'").fetchone()[0],
                "pending_actions": db.execute(
                    "SELECT COUNT(*) FROM pending_actions WHERE resolved IS NULL").fetchone()[0],
                "download_watches": db.execute(
                    "SELECT COUNT(*) FROM request_watches WHERE notified IS NULL").fetchone()[0],
                "actions": db.execute("SELECT COUNT(*) FROM actions").fetchone()[0],
                "open_loops": db.execute(
                    "SELECT COUNT(*) FROM open_loops_store WHERE state='open'").fetchone()[0],
            }
