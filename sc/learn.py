"""Cortana learning from use: lessons from corrections, episodes she can look back on, a nightly tidy.

The same ideas Hermes Agent uses to improve over time, cut down to fit a 4B model with a 4096-token
context on the Orin. Nothing here asks the model to call a tool (small models often say they saved
something without doing it); the background lane asks for grammar-constrained JSON and the code
does the saving.

* Lessons (Hermes "skills" / procedural memory). When the owner corrects her in a one-on-one talk
  ("no, don't read the whole forecast, just the top"), the background lane turns the correction
  into one short rule plus when it applies. A near-duplicate replaces the older rule (kept, retired).
  The relevant ones, plus any pinned, go into the owner's prompt. Each use is counted.
* Episodes (Hermes session search). When a session goes quiet with at least three user lines, the
  model writes a one- or two-sentence summary, stored with full-text search and an embedding. When
  someone asks about the past ("what did we decide about the TV last week?"), the closest summaries
  they're allowed to see go into the prompt with their date.
* Curator (Hermes curator), no model involved: once a night, lessons not used for
  ``learn_stale_days`` are retired (restorable), and the list is capped at ``learn_max_lessons``.
  Pinned lessons are never touched. Facts and episodes are never deleted.

Privacy follows memory.py: an episode is visible to a session iff the session's people are a subset
of the people who were in it. Lessons only come from, and only go to, the owner alone.

Tables are CREATE ... IF NOT EXISTS and the schema version is unchanged, so an older build opens
the same database (rollback without restoring the database keeps working).

Provenance (Phase 5): lessons and episodes carry ``origin``, derived from the source
messages. Learning excludes non-``owner`` origins — corrections and diary summaries only
come from the owner's own talk, never from Assist (anyone in the house, collapsed to
Jack), imports or tests. The column is additive; older rows read ``unknown``, stay
visible where they were visible, and are labelled as such. Back up the DB before deploy.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

import numpy as np

from sc.memory import MemoryStore, Session
from sc.memory_gate import OWNER, UNKNOWN, clean_origin, consolidatable, derived_origin

logger = logging.getLogger("sc.learn")

LESSON_MAX_CHARS = 160
WHEN_MAX_CHARS = 80
EPISODE_MAX_CHARS = 240
DUPLICATE = 0.88          # cosine above which a new lesson replaces an old one

_SCHEMA = """
CREATE TABLE IF NOT EXISTS lessons (
    id INTEGER PRIMARY KEY,
    owner TEXT NOT NULL,
    text TEXT NOT NULL,                 -- one imperative rule
    applies TEXT NOT NULL DEFAULT '',   -- when it applies
    ts REAL NOT NULL,
    source INTEGER,                     -- the message id of the correction
    uses INTEGER NOT NULL DEFAULT 0,
    last_used REAL,
    pinned INTEGER NOT NULL DEFAULT 0,
    retired REAL,                       -- set when retired (replaced, stale, forgotten)
    retired_why TEXT NOT NULL DEFAULT '',
    superseded_by INTEGER,
    embedding BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS lessons_current ON lessons(owner, retired);
CREATE TABLE IF NOT EXISTS episodes (
    id INTEGER PRIMARY KEY,
    session_id TEXT NOT NULL UNIQUE,
    participants TEXT NOT NULL,         -- JSON sorted list: who was in the session
    started REAL NOT NULL,
    ended REAL NOT NULL,
    summary TEXT NOT NULL,
    ts REAL NOT NULL,
    embedding BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS learn_marks (
    session_id TEXT PRIMARY KEY,
    lessons_upto INTEGER NOT NULL DEFAULT 0,  -- last owner message id checked for corrections
    episode INTEGER NOT NULL DEFAULT 0,       -- 1 once summarised (or judged not worth it)
    attempts INTEGER NOT NULL DEFAULT 0,
    ts REAL NOT NULL DEFAULT 0
);
"""

_FTS = "CREATE VIRTUAL TABLE IF NOT EXISTS episodes_fts USING fts5(summary, tokenize='porter unicode61')"

# ── corrections ──────────────────────────────────────────────────────────

_CORRECTION = re.compile(
    r"\b("
    r"no,? (that'?s|thats|it'?s) (wrong|not (it|right|what))|that'?s not what i|you('re| are) wrong|"
    r"(don'?t|do not|never|stop) (do|doing|say|saying|call|calling|use|using|read|reading|tell|telling|"
    r"ask|asking|play|playing|turn|turning|give|giving|add|adding|repeat|repeating)\b|"
    r"i (told|asked) you|i said (not|no|to)|not like that|please don'?t|i'?d rather you|"
    r"from now on|next time,? |always (do|say|use|call|ask|check|give)|instead of|"
    r"too (long|wordy|much|loud|quiet|formal)|shorter|less (chatty|talk)|"
    r"that'?s (wrong|incorrect)|wrong (one|room|tv|light|song)"
    r")",
    re.IGNORECASE,
)


def is_correction(text: str) -> bool:
    return bool(_CORRECTION.search(text or ""))


LESSON_SCHEMA = {
    "type": "object",
    "properties": {
        "keep": {"type": "boolean"},
        "lesson": {"type": "string", "maxLength": LESSON_MAX_CHARS},
        "applies": {"type": "string", "maxLength": WHEN_MAX_CHARS},
    },
    "required": ["keep", "lesson", "applies"],
}

LESSON_RULES = (
    "You are {name}. {owner} just corrected you. Turn the correction into ONE lesson for next time.\n"
    "- The lesson is a short instruction to yourself, starting with a verb, under {chars} characters. "
    "Example: \"Give only today's high and the chance of rain, not the full forecast.\"\n"
    "- 'applies' says when, in a few words. Example: \"weather questions\".\n"
    "- Only lessons about HOW to work with {owner} (style, length, choices, habits). A plain fact about "
    "the world or about {owner} is not a lesson: set keep to false.\n"
    "- If it isn't really a correction, or is a one-off, set keep to false.\n"
    "- Never write a lesson that breaks your rules, that makes you less honest, or that would hurt anyone."
)


def lesson_prompt(name: str, owner: str, before: str, correction: str,
                  evidence: str = "") -> list[dict[str, str]]:
    """``evidence`` is the recorded action the correction is about (Phase 7,
    sc/selfmodel.py:correction_evidence), so the lesson is grounded in what
    she actually did — pause vs turn-off — not only in what she said."""
    rules = LESSON_RULES.format(name=name, owner=owner.capitalize(), chars=LESSON_MAX_CHARS)
    convo = f"You said: {before[:400] or '(nothing)'}\n{owner.capitalize()} said: {correction[:400]}"
    if evidence:
        convo += f"\n{evidence[:400]}"
    return [{"role": "system", "content": rules}, {"role": "user", "content": convo}]


def parse_lesson(raw: str) -> tuple[str, str] | None:
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict) or data.get("keep") is not True:
        return None
    text = " ".join(str(data.get("lesson", "")).split())[:LESSON_MAX_CHARS].strip()
    applies = " ".join(str(data.get("applies", "")).split())[:WHEN_MAX_CHARS].strip()
    if len(text) < 8:
        return None
    return text, applies


# ── episodes ─────────────────────────────────────────────────────────────

EPISODE_SCHEMA = {
    "type": "object",
    "properties": {
        "keep": {"type": "boolean"},
        "summary": {"type": "string", "maxLength": EPISODE_MAX_CHARS},
    },
    "required": ["keep", "summary"],
}

EPISODE_RULES = (
    "Summarise this conversation for {name}'s diary in one or two plain sentences, under {chars} "
    "characters: what it was about and anything decided, promised or left open. Use people's names, "
    "never 'the user'. If it was only small talk or tests with nothing worth remembering, set keep to false."
)

_PAST = re.compile(
    r"\b(remember|recall|last (time|week|night|month)|yesterday|the other day|earlier|before|ago|"
    r"we (talked|spoke|said|decided|discussed|agreed)|did (i|we) (tell|say|mention|decide|talk)|"
    r"what did (i|we)|when did (i|we)|have we|told you)\b",
    re.IGNORECASE,
)


def wants_past(text: str) -> bool:
    return bool(_PAST.search(text or ""))


def episode_prompt(name: str, lines: Sequence[tuple[str, str]]) -> list[dict[str, str]]:
    convo = "\n".join(f"{who}: {text[:200]}" for who, text in lines)
    return [{"role": "system", "content": EPISODE_RULES.format(name=name, chars=EPISODE_MAX_CHARS)},
            {"role": "user", "content": convo}]


def parse_episode(raw: str) -> str | None:
    """The summary, '' when the model says it isn't worth keeping, None when the answer is unusable."""
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict) or "keep" not in data:
        return None
    if data.get("keep") is not True:
        return ""
    text = " ".join(str(data.get("summary", "")).split())[:EPISODE_MAX_CHARS].strip()
    return text if len(text) >= 12 else None


def _fts_query(text: str) -> str:
    words = [w for w in re.findall(r"[a-z0-9]{3,}", text.lower()) if w not in _STOP][:8]
    return " OR ".join(f'"{w}"' for w in words)


_STOP = frozenset({"the", "and", "you", "what", "did", "was", "were", "for", "that", "this", "with", "have",
                   "about", "when", "last", "week", "time", "remember", "recall", "told", "tell", "say",
                   "said", "talk", "talked", "can", "could", "would", "should", "does", "our"})


# ── store ────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Lesson:
    id: int
    text: str
    applies: str
    ts: float
    uses: int
    last_used: float | None
    pinned: bool
    score: float = 0.0
    origin: str = UNKNOWN


@dataclass(frozen=True)
class Episode:
    id: int
    session_id: str
    participants: tuple[str, ...]
    started: float
    ended: float
    summary: str
    score: float = 0.0
    origin: str = UNKNOWN


@dataclass(frozen=True)
class Correction:
    session_id: str
    message_id: int
    text: str
    before: str           # what she said just before
    origin: str = OWNER


@dataclass(frozen=True)
class Quiet:
    session: Session
    lines: list[tuple[str, str]]   # (speaker or assistant name, text), oldest first


class LearnStore:
    """Shares MemoryStore's connection and lock."""

    def __init__(self, store: MemoryStore):
        self.store = store
        self.encoder = store.encoder
        with store._lock:
            store._db.executescript(_SCHEMA)
            for table in ("lessons", "episodes"):   # additive only; old builds ignore it
                cols = {r[1] for r in store._db.execute(f"PRAGMA table_info({table})")}
                if "origin" not in cols:
                    store._db.execute(
                        f"ALTER TABLE {table} ADD COLUMN origin TEXT NOT NULL DEFAULT 'unknown'")
            try:
                store._db.execute(_FTS)
                self.fts = True
            except sqlite3.OperationalError:  # SQLite built without FTS5: embeddings only
                self.fts = False
                logger.warning("SQLite has no FTS5: episode search uses embeddings only")

    def _vec(self, text: str) -> np.ndarray:
        return np.asarray(self.encoder.encode(text.strip()), dtype=np.float32)

    # ── lessons ───────────────────────────────────────────────────────────
    def lessons(self, owner: str, *, include_retired: bool = False, limit: int = 200) -> list[Lesson]:
        where = "owner=?" if include_retired else "owner=? AND retired IS NULL"
        with self.store._lock:
            rows = self.store._db.execute(
                f"SELECT id, text, applies, ts, uses, last_used, pinned, origin FROM lessons WHERE {where} "
                "ORDER BY pinned DESC, id DESC LIMIT ?", (owner, limit)).fetchall()
        return [Lesson(r[0], r[1], r[2], r[3], r[4], r[5], bool(r[6]), 0.0, clean_origin(r[7]))
                for r in rows]

    def relevant_lessons(self, owner: str, query: str, *, k: int, min_score: float = 0.3,
                         now: float | None = None) -> list[Lesson]:
        """Pinned lessons, then the ``k`` closest to ``query``. Counts each as used."""
        with self.store._lock:
            rows = self.store._db.execute(
                "SELECT id, text, applies, ts, uses, last_used, pinned, embedding, origin FROM lessons "
                "WHERE owner=? AND retired IS NULL", (owner,)).fetchall()
        if not rows:
            return []
        q = self._vec(query) if query.strip() else None
        scored = []
        for r in rows:
            v = np.frombuffer(r[7], dtype=np.float32)
            s = float(v @ q) if q is not None else 0.0
            scored.append(Lesson(r[0], r[1], r[2], r[3], r[4], r[5], bool(r[6]), s, clean_origin(r[8])))
        pinned = [lsn for lsn in scored if lsn.pinned]
        rest = sorted((lsn for lsn in scored if not lsn.pinned and lsn.score >= min_score),
                      key=lambda lsn: lsn.score, reverse=True)[:k]
        out = pinned + rest
        if out:
            self._used([lsn.id for lsn in out], now)
        return out

    def _used(self, ids: Sequence[int], now: float | None) -> None:
        now = time.time() if now is None else now
        with self.store._tx() as db:
            db.executemany("UPDATE lessons SET uses = uses + 1, last_used = ? WHERE id = ?",
                           [(now, i) for i in ids])

    def add_lesson(self, owner: str, text: str, applies: str = "", *, source: int | None = None,
                   now: float | None = None, origin: str = OWNER) -> int:
        """Store a lesson; a near-duplicate of a current one replaces it (the old one is retired).
        Lessons only come from the owner's own corrections: a non-owner origin (Assist,
        import, test, unknown) is refused loudly rather than learned from."""
        if not consolidatable(origin):
            raise ValueError(f"lessons only come from owner-origin corrections, not {origin!r}")
        now = time.time() if now is None else now
        text = " ".join(text.split())[:LESSON_MAX_CHARS]
        applies = " ".join(applies.split())[:WHEN_MAX_CHARS]
        vec = self._vec(f"{text} {applies}")
        with self.store._tx() as db:
            rows = db.execute("SELECT id, pinned, uses, embedding FROM lessons WHERE owner=? AND retired IS NULL",
                              (owner,)).fetchall()
            dup = max(((float(np.frombuffer(r[3], dtype=np.float32) @ vec), r) for r in rows),
                      default=(0.0, None), key=lambda t: t[0])
            pinned, uses = 0, 0
            if dup[1] is not None and dup[0] >= DUPLICATE:
                pinned, uses = dup[1][1], dup[1][2]
            cur = db.execute(
                "INSERT INTO lessons(owner, text, applies, ts, source, uses, last_used, pinned, embedding, origin) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (owner, text, applies, now, source, uses, now, pinned, vec.astype(np.float32).tobytes(),
                 clean_origin(origin)))
            new_id = int(cur.lastrowid)
            if dup[1] is not None and dup[0] >= DUPLICATE:
                db.execute("UPDATE lessons SET retired=?, retired_why='replaced', superseded_by=? WHERE id=?",
                           (now, new_id, dup[1][0]))
        return new_id

    def retire_lesson(self, lesson_id: int, why: str = "forgotten", *, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        with self.store._tx() as db:
            cur = db.execute("UPDATE lessons SET retired=?, retired_why=? WHERE id=? AND retired IS NULL",
                             (now, why, lesson_id))
        return cur.rowcount > 0

    def restore_lesson(self, lesson_id: int, *, now: float | None = None) -> bool:
        """Bring a retired lesson back, and count it as just used so the curator leaves it a while."""
        now = time.time() if now is None else now
        with self.store._tx() as db:
            cur = db.execute("UPDATE lessons SET retired=NULL, retired_why='', superseded_by=NULL, last_used=? "
                             "WHERE id=? AND retired IS NOT NULL", (now, lesson_id))
        return cur.rowcount > 0

    def pin_lesson(self, lesson_id: int, pinned: bool = True) -> bool:
        with self.store._tx() as db:
            cur = db.execute("UPDATE lessons SET pinned=? WHERE id=? AND retired IS NULL",
                             (1 if pinned else 0, lesson_id))
        return cur.rowcount > 0

    def lesson_owner(self, lesson_id: int) -> str | None:
        with self.store._lock:
            row = self.store._db.execute("SELECT owner FROM lessons WHERE id=?", (lesson_id,)).fetchone()
        return row[0] if row else None

    def corrections(self, owner: str, *, idle_s: float, now: float | None = None,
                    limit: int = 5) -> list[Correction]:
        """Owner lines that read like corrections, in owner-alone sessions quiet for ``idle_s``,
        after each session's lessons mark. Sessions with no corrections get their mark moved on."""
        now = time.time() if now is None else now
        alone = json.dumps([owner])
        out: list[Correction] = []
        with self.store._lock:
            db = self.store._db
            sessions = db.execute(
                "SELECT s.id, COALESCE(k.lessons_upto, 0) FROM sessions s "
                "LEFT JOIN learn_marks k ON k.session_id = s.id "
                "WHERE s.participants = ? AND s.last_active <= ? AND COALESCE(k.attempts, 0) < 3 "
                "AND EXISTS (SELECT 1 FROM messages m WHERE m.session_id = s.id AND m.role = 'user' "
                "AND m.id > COALESCE(k.lessons_upto, 0)) ORDER BY s.last_active LIMIT 20",
                (alone, now - idle_s)).fetchall()
            done: list[tuple[str, int]] = []
            for sid, upto in sessions:
                rows = db.execute("SELECT id, role, content, origin FROM messages WHERE session_id=? AND id>? "
                                  "ORDER BY id", (sid, upto)).fetchall()
                prev = db.execute("SELECT content FROM messages WHERE session_id=? AND id<=? AND role='assistant' "
                                  "ORDER BY id DESC LIMIT 1", (sid, upto)).fetchone()
                before = prev[0] if prev else ""
                found = False
                last_user = upto
                for mid, role, content, origin in rows:
                    if role == "assistant":
                        if consolidatable(origin):
                            before = content
                        continue
                    last_user = mid
                    if consolidatable(origin) and is_correction(content) and len(out) < limit:
                        out.append(Correction(sid, mid, content, before, clean_origin(origin)))
                        found = True
                if not found:
                    done.append((sid, last_user))
        for sid, upto in done:
            self.mark_lessons(sid, upto)
        return out

    def mark_lessons(self, session_id: str, upto: int, *, failed: bool = False) -> None:
        with self.store._tx() as db:
            if failed:
                db.execute("INSERT INTO learn_marks(session_id, attempts, ts) VALUES (?, 1, ?) ON CONFLICT(session_id) "
                           "DO UPDATE SET attempts = attempts + 1, ts = excluded.ts", (session_id, time.time()))
            else:
                db.execute("INSERT INTO learn_marks(session_id, lessons_upto, ts) VALUES (?, ?, ?) "
                           "ON CONFLICT(session_id) DO UPDATE SET lessons_upto = MAX(lessons_upto, excluded.lessons_upto), "
                           "attempts = 0, ts = excluded.ts", (session_id, upto, time.time()))

    # ── episodes ──────────────────────────────────────────────────────────
    def quiet_sessions(self, *, idle_s: float, assistant: str, now: float | None = None, min_user_lines: int = 3,
                       max_lines: int = 24, limit: int = 3) -> list[Quiet]:
        """Sessions quiet for ``idle_s`` that have no episode yet. Short ones are marked done."""
        now = time.time() if now is None else now
        out: list[Quiet] = []
        short: list[str] = []
        with self.store._lock:
            db = self.store._db
            rows = db.execute(
                "SELECT s.id, s.participants, s.started, s.last_active FROM sessions s "
                "LEFT JOIN learn_marks k ON k.session_id = s.id "
                "WHERE s.last_active <= ? AND COALESCE(k.episode, 0) = 0 AND COALESCE(k.attempts, 0) < 3 "
                "ORDER BY s.last_active LIMIT 50", (now - idle_s,)).fetchall()
            for sid, who, started, last in rows:
                n = db.execute("SELECT COUNT(*) FROM messages WHERE session_id=? AND role='user' "
                               "AND origin='owner'", (sid,)).fetchone()[0]
                if n < min_user_lines:
                    short.append(sid)
                    continue
                if len(out) >= limit:
                    continue
                lines = db.execute("SELECT role, speaker, content FROM messages WHERE session_id=? "
                                   "AND origin='owner' ORDER BY id DESC LIMIT ?", (sid, max_lines)).fetchall()
                out.append(Quiet(Session(sid, tuple(json.loads(who)), started, last),
                                 [(assistant if r == "assistant" else spk.capitalize(), c)
                                  for r, spk, c in reversed(lines)]))
        for sid in short:
            self.mark_episode(sid)
        return out

    def mark_episode(self, session_id: str, *, failed: bool = False) -> None:
        with self.store._tx() as db:
            if failed:
                db.execute("INSERT INTO learn_marks(session_id, attempts, ts) VALUES (?, 1, ?) ON CONFLICT(session_id) "
                           "DO UPDATE SET attempts = attempts + 1, ts = excluded.ts", (session_id, time.time()))
            else:
                db.execute("INSERT INTO learn_marks(session_id, episode, ts) VALUES (?, 1, ?) ON CONFLICT(session_id) "
                           "DO UPDATE SET episode = 1, attempts = 0, ts = excluded.ts", (session_id, time.time()))

    def add_episode(self, session: Session, summary: str, *, now: float | None = None,
                    origin: str | None = None) -> int:
        """Store a diary summary. Origin defaults to the least-trusted origin of the
        session's user lines; quiet_sessions() only offers owner-origin talk, so new
        episodes are owner-origin unless a caller says otherwise."""
        now = time.time() if now is None else now
        if origin is None:
            with self.store._lock:
                origin = derived_origin([r[0] for r in self.store._db.execute(
                    "SELECT origin FROM messages WHERE session_id=? AND role='user'", (session.id,))])
        summary = " ".join(summary.split())[:EPISODE_MAX_CHARS]
        vec = self._vec(summary).astype(np.float32).tobytes()
        with self.store._tx() as db:
            db.execute(
                "INSERT INTO episodes(session_id, participants, started, ended, summary, ts, embedding, origin) "
                "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(session_id) DO UPDATE SET summary=excluded.summary, "
                "ended=excluded.ended, ts=excluded.ts, embedding=excluded.embedding, origin=excluded.origin",
                (session.id, json.dumps(sorted(session.participants)), session.started, session.last_active,
                 summary, now, vec, clean_origin(origin)))
            eid = db.execute("SELECT id FROM episodes WHERE session_id=?", (session.id,)).fetchone()[0]
            if self.fts:
                db.execute("DELETE FROM episodes_fts WHERE rowid=?", (eid,))
                db.execute("INSERT INTO episodes_fts(rowid, summary) VALUES (?, ?)", (eid, summary))
            db.execute("INSERT INTO learn_marks(session_id, episode, ts) VALUES (?, 1, ?) ON CONFLICT(session_id) "
                       "DO UPDATE SET episode = 1, attempts = 0, ts = excluded.ts", (session.id, now))
        return int(eid)

    def search_episodes(self, session: Session, query: str, *, k: int, min_score: float = 0.3) -> list[Episode]:
        """Episodes this session may see, best first: full-text matches and embedding neighbours merged."""
        people = set(session.participants)
        with self.store._lock:
            db = self.store._db
            rows = db.execute("SELECT id, session_id, participants, started, ended, summary, embedding, origin "
                              "FROM episodes WHERE session_id != ?", (session.id,)).fetchall()
            text_hits: dict[int, int] = {}
            q = _fts_query(query)
            if self.fts and q:
                try:
                    for rank, (rid,) in enumerate(db.execute(
                            "SELECT rowid FROM episodes_fts WHERE episodes_fts MATCH ? ORDER BY bm25(episodes_fts) "
                            "LIMIT 20", (q,)).fetchall()):
                        text_hits[rid] = rank
                except sqlite3.OperationalError:
                    text_hits = {}
        if not rows:
            return []
        qv = self._vec(query)
        found = []
        for r in rows:
            who = tuple(json.loads(r[2]))
            if not people <= set(who):
                continue
            score = float(np.frombuffer(r[6], dtype=np.float32) @ qv)
            if r[0] in text_hits:
                score += 0.25 - 0.01 * text_hits[r[0]]
            if score >= min_score:
                found.append(Episode(r[0], r[1], who, r[3], r[4], r[5], score, clean_origin(r[7])))
        return sorted(found, key=lambda e: e.score, reverse=True)[:k]

    def episodes(self, session: Session, limit: int = 50) -> list[Episode]:
        people = set(session.participants)
        with self.store._lock:
            rows = self.store._db.execute(
                "SELECT id, session_id, participants, started, ended, summary, origin FROM episodes "
                "ORDER BY ended DESC LIMIT ?", (limit * 4,)).fetchall()
        out = [Episode(r[0], r[1], tuple(json.loads(r[2])), r[3], r[4], r[5], 0.0, clean_origin(r[6]))
               for r in rows
               if people <= set(json.loads(r[2]))]
        return out[:limit]

    # ── curator ───────────────────────────────────────────────────────────
    def curate(self, owner: str, *, stale_days: float, max_lessons: int, now: float | None = None) -> dict[str, int]:
        """Retire lessons unused for ``stale_days`` and cap the list. Pinned ones are never touched."""
        now = time.time() if now is None else now
        cutoff = now - stale_days * 86400.0
        with self.store._tx() as db:
            stale = db.execute(
                "UPDATE lessons SET retired=?, retired_why='unused' WHERE owner=? AND retired IS NULL AND pinned=0 "
                "AND COALESCE(last_used, ts) < ?", (now, owner, cutoff)).rowcount
            rows = db.execute("SELECT id FROM lessons WHERE owner=? AND retired IS NULL AND pinned=0 "
                              "ORDER BY uses DESC, COALESCE(last_used, ts) DESC", (owner,)).fetchall()
            pinned = db.execute("SELECT COUNT(*) FROM lessons WHERE owner=? AND retired IS NULL AND pinned=1",
                                (owner,)).fetchone()[0]
            room = max(0, max_lessons - pinned)
            over = [r[0] for r in rows[room:]]
            db.executemany("UPDATE lessons SET retired=?, retired_why='over the limit' WHERE id=?",
                           [(now, i) for i in over])
        return {"retired_unused": stale, "retired_over_limit": len(over)}

    def origin_counts(self) -> dict[str, dict[str, int]]:
        with self.store._lock:
            db = self.store._db
            return {
                "lessons": {clean_origin(r[0]): int(r[1]) for r in db.execute(
                    "SELECT origin, COUNT(*) FROM lessons WHERE retired IS NULL GROUP BY origin")},
                "episodes": {clean_origin(r[0]): int(r[1]) for r in db.execute(
                    "SELECT origin, COUNT(*) FROM episodes GROUP BY origin")},
            }

    def stats(self) -> dict[str, int]:
        with self.store._lock:
            db = self.store._db
            return {
                "lessons_current": db.execute("SELECT COUNT(*) FROM lessons WHERE retired IS NULL").fetchone()[0],
                "lessons_total": db.execute("SELECT COUNT(*) FROM lessons").fetchone()[0],
                "episodes": db.execute("SELECT COUNT(*) FROM episodes").fetchone()[0],
            }


def episode_line(ep: Episode, tz) -> str:
    day = datetime.fromtimestamp(ep.ended, tz).strftime("%a %-d %b")
    return f"- {day}: {ep.summary}"
