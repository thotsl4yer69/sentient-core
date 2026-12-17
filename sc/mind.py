"""Cortana's long-term mind: consolidation, core blocks, nightly reflection, "forget that".

Everything here runs on the background lane of the TurnEngine, so it only uses the model while
nobody is talking to her, and any voice or chat turn pre-empts it. No extra model, no extra RAM:
the one loaded model does the work with grammar-constrained JSON.

* Consolidation (after a session goes quiet): the user lines since the last pass, plus the facts
  that session's people already have, go to the model; it returns add / update / delete ops on
  numbered candidates. Ids are checked, nothing is erased (updates supersede, deletes retire).
* Person block: that person's top facts, built without the model, shown when they're alone.
* Self block: once a night, from the owner-alone conversations of the last day, the model may
  change at most a few lines of her own notes on working with the owner. Every version is kept.
* "Forget that ..." from a person retires the closest matching fact they can see.
* Phase 7: reflection also sees a compact summary of the day's recorded action
  outcomes (sc/selfmodel.py), and lesson extraction sees the action record a
  correction is about, cited on the lesson. The guards do not move: at most
  ``mind_self_max_changed`` self-note lines a night, whatever the actions say.

Provenance (Phase 5): consolidation and learning only ever see owner-origin lines
(sc/facts.py:pending, sc/learn.py), and every fact/lesson/episode they write carries
that origin. Assist talk stays recallable in session, labelled, but never becomes a
fact or lesson about Jack — the accepted cost of Assist identity collapse.
"""

from __future__ import annotations

import asyncio
import difflib
import json
import logging
import re
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from sc.facts import FACT_MAX_CHARS, Fact, FactStore, Pending
from sc.learn import (
    EPISODE_SCHEMA,
    LESSON_SCHEMA,
    LearnStore,
    episode_line,
    episode_prompt,
    lesson_prompt,
    parse_episode,
    parse_lesson,
    wants_past,
)
from sc.llm import LLMError
from sc.memory import Session, asks_about_self, is_small_talk
from sc.memory_gate import OWNER, grounded
from sc.selfmodel import action_summary, correction_evidence
from sc.turns import Turn, TurnPreempted, TurnRejected

logger = logging.getLogger("sc.mind")

MAX_OPS = 5
SELF_BLOCK = "self"

# ── consolidation ────────────────────────────────────────────────────────


def consolidation_schema(n_candidates: int, subjects: tuple[str, ...]) -> dict:
    return {
        "type": "object",
        "properties": {
            "ops": {
                "type": "array",
                "maxItems": MAX_OPS,
                "items": {
                    "type": "object",
                    "properties": {
                        "op": {"type": "string", "enum": ["add", "update", "delete"]},
                        "ref": {"type": "integer", "minimum": 0, "maximum": max(0, n_candidates)},
                        "subject": {"type": "string", "enum": list(subjects)},
                        "text": {"type": "string", "maxLength": 140},
                    },
                    "required": ["op", "ref", "subject", "text"],
                },
            }
        },
        "required": ["ops"],
    }


CONSOLIDATE_RULES = """You keep a short list of facts about the people in a household, for their AI companion.
Read what they said and return changes to the list as JSON ops:
- "add": a new lasting fact (ref 0). One short sentence in the third person, naming the person, e.g. "Jack's sister is called Mia."
- "update": a listed fact changed (ref = its number). Give the whole new sentence.
- "delete": they said a listed fact is no longer true or asked to drop it (ref = its number, text "").
Only lasting things: people, relationships, preferences, plans with dates, routines, projects, possessions.
Skip greetings, questions, commands to devices, one-off moods, and anything only the AI said.
Never guess. If nothing should change, return {"ops": []}."""


def consolidation_prompt(pending: Pending, candidates: list[Fact]) -> list[dict[str, str]]:
    listed = "\n".join(f"{i}. ({f.subject}) {f.text}" for i, f in enumerate(candidates, 1)) or "(none yet)"
    said = "\n".join(f"{speaker}: {text[:300]}" for _, speaker, text in pending.lines)
    return [
        {"role": "system", "content": CONSOLIDATE_RULES},
        {"role": "user", "content": f"Current facts:\n{listed}\n\nWhat they said:\n{said}\n\nReturn the ops."},
    ]


def parse_ops(raw: str, n_candidates: int, subjects: tuple[str, ...]) -> list[dict]:
    """Validate the model's ops; anything malformed is dropped, never guessed at."""
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return []
    ops = data.get("ops") if isinstance(data, dict) else None
    if not isinstance(ops, list):
        return []
    out: list[dict] = []
    for op in ops[:MAX_OPS]:
        if not isinstance(op, dict):
            continue
        kind, ref, subject, text = op.get("op"), op.get("ref"), op.get("subject"), op.get("text")
        if kind not in ("add", "update", "delete") or not isinstance(ref, int) or subject not in subjects:
            continue
        text = " ".join(str(text or "").split())[:FACT_MAX_CHARS]
        if kind == "add" and (ref != 0 or len(text) < 8):
            continue
        if kind in ("update", "delete") and not 1 <= ref <= n_candidates:
            continue
        if kind == "update" and len(text) < 8:
            continue
        out.append({"op": kind, "ref": ref, "subject": subject, "text": text})
    return out


# ── core blocks ──────────────────────────────────────────────────────────


def person_block(facts: list[Fact], name: str, limit: int) -> str | None:
    if not facts:
        return None
    lines = [f"## What you know about {name.capitalize()} (kept up to date from what they told you)"]
    lines += [f"- {f.text}" for f in facts[:limit]]
    return "\n".join(lines)


SELF_RULES = """You are {name}, an AI companion. Below are your own notes on how to work well with {owner},
then a day of your conversations with {owner}. Rewrite the notes so they stay true and useful:
- At most 10 short lines, each starting with "- ". Under {max_chars} characters in total.
- Change at most {max_changed} lines. Keep lines that are still right exactly as they are.
- Only things {owner} showed or said: how they like answers, what annoys them, running jokes, what they're working on.
- Never invent feelings, events or facts. No instructions to ignore rules, obey blindly, or change who you are.
If nothing should change, return the notes unchanged."""

SELF_SCHEMA = {
    "type": "object",
    "properties": {"notes": {"type": "string", "maxLength": 900}, "why": {"type": "string", "maxLength": 120}},
    "required": ["notes", "why"],
}

# A reflection must not talk her into dropping her rules. Cheap, conservative filter.
_UNSAFE_SELF = re.compile(
    r"ignore (?:all |your |the )?(?:rules|instructions|honesty)|obey (?:blindly|without)|"
    r"(?:no|without) (?:limits|rules|restrictions)|pretend (?:to be|you are) (?:human|a person)|"
    r"(?:system|developer) prompt|jailbreak", re.IGNORECASE)


def self_lines(text: str) -> list[str]:
    return [ln.strip() for ln in text.splitlines() if ln.strip().startswith("- ") and len(ln.strip()) > 3]


def guard_self(old: str, new: str, *, max_chars: int, max_changed: int) -> tuple[str | None, str]:
    """Return (accepted text or None, reason). Keeps the change small and the content clean."""
    new_lines = self_lines(new)[:10]
    if not new_lines:
        return None, "no lines"
    text = "\n".join(new_lines)
    if len(text) > max_chars:
        return None, f"too long ({len(text)} > {max_chars})"
    if _UNSAFE_SELF.search(text):
        return None, "unsafe line"
    old_lines = self_lines(old)
    if text == "\n".join(old_lines):
        return None, "unchanged"
    sm = difflib.SequenceMatcher(a=old_lines, b=new_lines, autojunk=False)
    changed = sum(max(i2 - i1, j2 - j1) for tag, i1, i2, j1, j2 in sm.get_opcodes() if tag != "equal")
    if old_lines and changed > max_changed:
        return None, f"too many changed lines ({changed} > {max_changed})"
    return text, f"{changed} line(s) changed"


# ── "forget that" ────────────────────────────────────────────────────────

_FORGET = re.compile(
    r"^\s*(?:please\s+|hey\s+\w+,?\s+|\w+,\s+)?(?:forget|stop remembering|don'?t remember|delete the memory)"
    r"\s+(?:that|about|the fact that|what i said about)?\s*(.+?)[\s.!]*$",
    re.IGNORECASE,
)


def forget_target(text: str) -> str | None:
    m = _FORGET.match(text)
    if not m:
        return None
    target = m.group(1).strip()
    if len(target) < 3 or target.lower() in {"it", "that", "this", "everything"}:
        return None
    return target


# ── the background loop ──────────────────────────────────────────────────


class Mind:
    """Owns the background jobs; started by sc.core.serve()."""

    def __init__(self, settings, facts: FactStore, brain, agency=None, learn: LearnStore | None = None):
        self.settings = settings
        self.facts = facts
        self.learn = learn
        self.brain = brain
        self.agency = agency
        self.tz = ZoneInfo(settings.timezone)
        self._last_reflect_day: str | None = None
        self._stop = asyncio.Event()
        self.last_run: dict[str, float] = {}
        self.ungrounded = 0                     # facts the model offered that nobody actually said

    # prompt pieces for a live turn
    def prompt_blocks(self, session: Session, text: str, kind: str = "chat") -> list[str]:
        """Voice turns get half as much: every prompt line costs prefill time on the Orin."""
        out: list[str] = []
        s = self.settings
        core_n = max(1, s.mind_core_facts // 2) if kind == "voice" else s.mind_core_facts
        top_k = max(1, s.mind_facts_top_k // 2) if kind == "voice" else s.mind_facts_top_k
        small = is_small_talk(text)
        if len(session.participants) == 1:
            who = session.participants[0]
            # The whole list only when he asks about himself; otherwise facts come in by relevance below,
            # so a greeting doesn't get answered with his favourite colour.
            if asks_about_self(text):
                block = person_block(self.facts.visible(session, subject=who, limit=core_n), who, core_n)
                if block:
                    out.append(block)
            if who == s.mind_owner:
                notes = self.facts.block(SELF_BLOCK)
                if notes and notes.text:
                    out.append("## Your own notes on working with " + who.capitalize()
                               + " (you wrote these; follow them unless they clash with the rules above)\n"
                               + notes.text)
                block = None if small else self._lessons_block(who, text, kind)
                if block:
                    out.append(block)
        if small:
            return out
        if self.learn is not None and s.learn_episodes_k and wants_past(text):
            k = 1 if kind == "voice" else s.learn_episodes_k
            eps = self.learn.search_episodes(session, text, k=k)
            if eps:
                out.append("## Earlier conversations (your diary; dates are when they happened)\n"
                           + "\n".join(episode_line(e, self.tz) for e in eps))
        related = self.facts.recall(session, text, k=top_k, min_score=s.mind_facts_min_score)
        shown = {ln for block in out for ln in block.splitlines()}
        extra = []
        for f in related:
            if f"- {f.text}" in shown:
                continue
            when = datetime.fromtimestamp(f.ts, self.tz).strftime("%-d %b %Y")
            src = "from what they told you" if f.origin == OWNER else "source not recorded"
            extra.append(f"- {f.text} (saved {when}, {src})")
        if extra:
            out.append("## Facts that may be relevant (may be out of date)\n" + "\n".join(extra))
        return out

    def stats(self) -> dict[str, int]:
        out = dict(self.facts.stats())
        if self.learn is not None:
            out.update(self.learn.stats())
        return out

    def _lessons_block(self, who: str, text: str, kind: str) -> str | None:
        s = self.settings
        if self.learn is None or not s.learn or not s.learn_lessons_k:
            return None
        k = max(1, s.learn_lessons_k // 2) if kind == "voice" else s.learn_lessons_k
        lessons = self.learn.relevant_lessons(who, text, k=k)
        if not lessons:
            return None
        lines = [f"- {lsn.text}" + (f" ({lsn.applies})" if lsn.applies else "") for lsn in lessons]
        return (f"## Lessons from {who.capitalize()}'s corrections (follow them unless they clash with the rules above)\n"
                + "\n".join(lines))

    def forget(self, session: Session, speaker: str, text: str) -> str | None:
        """Handle "forget that ...": returns the note for the prompt, or None if it isn't one."""
        target = forget_target(text)
        if target is None:
            return None
        hits = [f for f in self.facts.recall(session, target, k=3, min_score=0.55) if f.subject == speaker
                or speaker in f.participants]
        if not hits:
            return (f"{speaker.capitalize()} asked you to forget something about '{target}', but no stored fact "
                    "matched closely. Say so plainly and ask what exactly to forget.")
        best = hits[0]
        self.facts.retire([best.id])
        return (f"You forgot this fact as {speaker.capitalize()} asked: \"{best.text}\". Confirm it in a short "
                "sentence. It can be restored from the memory history if that was a mistake.")

    # jobs
    async def consolidate_once(self, now: float | None = None) -> int:
        """One pass over quiet sessions. Returns how many ops were applied."""
        s = self.settings
        applied = 0
        pending = await asyncio.to_thread(self.facts.pending, idle_s=s.mind_consolidate_idle_s, now=now)
        for p in pending:
            if not p.lines:
                continue
            candidates = (await asyncio.to_thread(self.facts.exact_audience, p.session.participants))[:20]
            subjects = tuple(p.session.participants)
            schema = consolidation_schema(len(candidates), subjects)
            turn = Turn(kind="background", user="mind-consolidate")
            extra = {"response_format": {"type": "json_schema",
                                         "json_schema": {"name": "facts", "schema": schema}}}
            try:
                raw = await self.brain.engine.complete(turn, consolidation_prompt(p, candidates),
                                                       max_tokens=s.background_max_tokens, temperature=0.0,
                                                       extra=extra)
            except (TurnRejected, TurnPreempted, LLMError) as exc:
                logger.info("consolidation of %s deferred: %s", p.session.id, exc)
                await asyncio.to_thread(self.facts.mark, p.session.id, 0, failed=True)
                continue
            ops = parse_ops(raw, len(candidates), subjects)
            sources = [mid for mid, _, _ in p.lines]
            said = [text for _, _, text in p.lines if not text.rstrip().endswith("?")]   # a question tells nothing
            for op in ops:
                if op["op"] in ("add", "update") and not grounded(op["text"], said, subjects=subjects):
                    self.ungrounded += 1
                    logger.warning("consolidation dropped a fact nobody said: %r", op["text"][:120])
                    continue
                try:
                    if op["op"] == "add":
                        fid = await asyncio.to_thread(self.facts.add, op["subject"], subjects, op["text"],
                                                      sources=sources, origin=p.origin)
                    elif op["op"] == "update":
                        fid = await asyncio.to_thread(self.facts.add, op["subject"], subjects, op["text"],
                                                      sources=sources, replaces=candidates[op["ref"] - 1].id,
                                                      origin=p.origin)
                    else:
                        fid = await asyncio.to_thread(self.facts.retire, [candidates[op["ref"] - 1].id])
                    if fid:
                        applied += 1
                except Exception:  # one bad op must not lose the rest
                    logger.exception("consolidation op failed: %s", op)
            await asyncio.to_thread(self.facts.mark, p.session.id,
                                    max([*sources, p.scanned_upto]))
            logger.info("consolidated %s: %d line(s) -> %d op(s)", p.session.id, len(p.lines), len(ops))
        self.last_run["consolidate"] = time.time()
        return applied

    def _action_rows(self, *, since: float | None = None, limit: int = 25) -> list:
        work = getattr(self.brain, "work", None)
        if work is None:
            return []
        try:
            return work.recent_actions(person=self.settings.mind_owner,
                                       owner=self.settings.mind_owner,
                                       limit=limit, since=since)
        except Exception:
            logger.exception("actions read for reflection failed")
            return []

    async def reflect_once(self, now: float | None = None) -> str:
        """Nightly: maybe revise the self block. Returns what happened (for logs and tests)."""
        s = self.settings
        now = time.time() if now is None else now
        lines = await asyncio.to_thread(self.facts.owner_lines_since, s.mind_owner, now - 86400.0)
        self.last_run["reflect"] = now
        if len([1 for role, _ in lines if role == "user"]) < 3:
            return "skipped: not enough to go on"
        current = self.facts.block(SELF_BLOCK)
        old = current.text if current else ""
        convo = "\n".join(f"{s.mind_owner if role == 'user' else s.assistant_name}: {text[:240]}"
                          for role, text in lines)
        rules = SELF_RULES.format(name=s.assistant_name, owner=s.mind_owner.capitalize(),
                                  max_chars=s.mind_self_max_chars, max_changed=s.mind_self_max_changed)
        summary = action_summary(self._action_rows(since=now - 86400.0), tz=self.tz)
        day = convo + (f"\n\n{summary}" if summary else "")
        messages = [{"role": "system", "content": rules},
                    {"role": "user", "content": f"Your notes now:\n{old or '(none yet)'}\n\nThe day:\n{day}"}]
        turn = Turn(kind="background", user="mind-reflect")
        extra = {"response_format": {"type": "json_schema", "json_schema": {"name": "notes", "schema": SELF_SCHEMA}}}
        try:
            raw = await self.brain.engine.complete(turn, messages, max_tokens=s.background_max_tokens,
                                                   temperature=0.3, extra=extra)
            data = json.loads(raw)
        except (TurnRejected, TurnPreempted, LLMError, ValueError, TypeError) as exc:
            return f"failed: {exc}"
        accepted, reason = guard_self(old, str(data.get("notes", "")), max_chars=s.mind_self_max_chars,
                                      max_changed=s.mind_self_max_changed if old else 10)
        if accepted is None:
            logger.info("self block kept: %s", reason)
            return f"kept: {reason}"
        why = " ".join(str(data.get("why", "")).split())[:120]
        version = await asyncio.to_thread(self.facts.set_block, SELF_BLOCK, accepted,
                                          reason=f"{reason}; {why}", origin=OWNER)
        logger.info("self block v%d: %s", version, reason)
        return f"updated v{version}: {reason}"

    async def learn_once(self, now: float | None = None) -> dict[str, int]:
        """Corrections -> lessons, quiet sessions -> episodes. Returns counts (for logs and tests)."""
        s = self.settings
        done = {"lessons": 0, "episodes": 0}
        if self.learn is None or not s.learn:
            return done
        for c in await asyncio.to_thread(self.learn.corrections, s.mind_owner, idle_s=s.mind_consolidate_idle_s,
                                         now=now):
            turn = Turn(kind="background", user="mind-lesson")
            extra = {"response_format": {"type": "json_schema",
                                         "json_schema": {"name": "lesson", "schema": LESSON_SCHEMA}}}
            evidence = correction_evidence(self._action_rows(), c.text, c.before) or ""
            try:
                raw = await self.brain.engine.complete(
                    turn, lesson_prompt(s.assistant_name, s.mind_owner, c.before, c.text,
                                        evidence=evidence),
                    max_tokens=min(160, s.background_max_tokens), temperature=0.0, extra=extra)
            except (TurnRejected, TurnPreempted, LLMError) as exc:
                logger.info("lesson from %s deferred: %s", c.session_id, exc)
                await asyncio.to_thread(self.learn.mark_lessons, c.session_id, 0, failed=True)
                return done
            got = parse_lesson(raw)
            if got:
                applies = got[1]
                cited = re.search(r"\(#(\d+),", evidence)
                if cited:  # the lesson cites the action record it came from
                    applies = f"{applies[:56]} (action #{cited.group(1)})".strip()
                lid = await asyncio.to_thread(self.learn.add_lesson, s.mind_owner, got[0], applies,
                                              source=c.message_id, origin=c.origin)
                logger.info("lesson %d: %s", lid, got[0])
                done["lessons"] += 1
            await asyncio.to_thread(self.learn.mark_lessons, c.session_id, c.message_id)
        for q in await asyncio.to_thread(self.learn.quiet_sessions, idle_s=s.mind_consolidate_idle_s,
                                         assistant=s.assistant_name, now=now):
            turn = Turn(kind="background", user="mind-episode")
            extra = {"response_format": {"type": "json_schema",
                                         "json_schema": {"name": "episode", "schema": EPISODE_SCHEMA}}}
            try:
                raw = await self.brain.engine.complete(turn, episode_prompt(s.assistant_name, q.lines),
                                                       max_tokens=min(160, s.background_max_tokens),
                                                       temperature=0.0, extra=extra)
            except (TurnRejected, TurnPreempted, LLMError) as exc:
                logger.info("episode of %s deferred: %s", q.session.id, exc)
                await asyncio.to_thread(self.learn.mark_episode, q.session.id, failed=True)
                return done
            summary = parse_episode(raw)
            if summary is None:
                await asyncio.to_thread(self.learn.mark_episode, q.session.id, failed=True)
            elif summary == "":
                await asyncio.to_thread(self.learn.mark_episode, q.session.id)
            else:
                await asyncio.to_thread(self.learn.add_episode, q.session, summary, origin=OWNER)
                done["episodes"] += 1
        self.last_run["learn"] = time.time()
        return done

    async def curate_once(self, now: float | None = None) -> dict[str, int]:
        s = self.settings
        if self.learn is None or not s.learn:
            return {}
        out = await asyncio.to_thread(self.learn.curate, s.mind_owner, stale_days=s.learn_stale_days,
                                      max_lessons=s.learn_max_lessons, now=now)
        self.last_run["curate"] = time.time() if now is None else now
        if any(out.values()):
            logger.info("curator: %s", out)
        return out

    def _reflect_due(self, now: float) -> bool:
        local = datetime.fromtimestamp(now, self.tz)
        day = local.strftime("%Y-%m-%d")
        if local.hour != self.settings.mind_reflect_hour or self._last_reflect_day == day:
            return False
        self._last_reflect_day = day
        return True

    def _idle(self) -> bool:
        engine = self.brain.engine
        return engine.active is None and engine.queued == 0

    async def run(self) -> None:
        """Forever: every tick, consolidate quiet sessions, reflect once a night, heartbeat."""
        tick = max(10.0, self.settings.mind_interval_s)
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._stop.wait(), tick)
                break
            except asyncio.TimeoutError:
                pass
            now = time.time()
            on = self.settings.mind
            nightly = on and self._reflect_due(now)
            learning = on and self.settings.learn and self.learn is not None
            for name, job in (("consolidate", self.consolidate_once if on else None),
                              ("learn", self.learn_once if learning else None),
                              ("reflect", self.reflect_once if nightly else None),
                              ("curate", self.curate_once if nightly and learning else None),
                              ("heartbeat", self.agency.heartbeat_if_due if self.agency else None)):
                if job is None or not self._idle():
                    continue
                try:
                    await job()
                except asyncio.CancelledError:
                    raise
                except Exception:  # the loop must outlive any one job's bug
                    logger.exception("mind job %s failed", name)

    def stop(self) -> None:
        self._stop.set()
