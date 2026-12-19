"""Background work on the idle lane, and the timer clock.

* ``Jobs.run_once``: takes the oldest queued job while nobody is talking (every model call is a
  ``background`` turn, which any person's turn pre-empts). Kinds:
  - ``skill``: after several tools worked together, the model writes one reusable skill (a "when"
    line and the steps in plain words) as grammar-constrained JSON; the code stores it.
  - ``summary``: talk older than the prompt's history window is folded into a short summary, so a long
    conversation doesn't lose its start.
  - ``research``: a "look into it" job. The agent loop runs with the background step budget, then a
    short answer is written, saved as a note and sent as a notice.
  - ``index``: a batch of the offline vault is indexed.
* ``Clock.run``: rings due timers and reminders once a second (a notice on MQTT that the "Cortana
  notice" automation in Home Assistant shows or speaks).
"""

from __future__ import annotations

import asyncio
import json
import logging
import time

from sc.agency import NOTICE_TOPIC
from sc.harness import found_block
from sc.llm import LLMError
from sc.memory import Session
from sc.memory_gate import accept, derived_origin
from sc.selfmodel import log_action
from sc.turns import Turn, TurnPreempted, TurnRejected

logger = logging.getLogger("sc.jobs")

SKILL_SCHEMA = {
    "type": "object",
    "properties": {
        "worth": {"type": "boolean"},
        "name": {"type": "string", "maxLength": 40},
        "when": {"type": "string", "maxLength": 120},
        "steps": {"type": "string", "maxLength": 240},
    },
    "required": ["worth", "name", "when", "steps"],
}
SUMMARY_SCHEMA = {"type": "object", "properties": {"summary": {"type": "string", "maxLength": 600}},
                  "required": ["summary"]}
ANSWER_SCHEMA = {"type": "object", "properties": {"answer": {"type": "string", "maxLength": 500}},
                 "required": ["answer"]}


def skill_prompt(ask: str, steps: list[dict]) -> list[dict[str, str]]:
    listed = "\n".join(f"{i}. {s.get('tool', '?')} {json.dumps(s.get('args', {}), ensure_ascii=False)} -> {s.get('result', '')}"
                       for i, s in enumerate(steps, 1))
    return [
        {"role": "system", "content":
            "You turn one solved request into a reusable skill for a home AI's planner. A skill says WHEN it "
            "applies, in general words (not this exact request, no names, numbers or private details), and the "
            "STEPS (which tools, in order, and what to feed each). Set worth to false if the steps were obvious "
            "or only fit this one request. JSON only."},
        {"role": "user", "content": f"Request: \"{ask}\"\nSteps that worked:\n{listed}"},
    ]


def summary_prompt(name: str, previous: str, lines: list[tuple[str, str]]) -> list[dict[str, str]]:
    talk = "\n".join(f"{who}: {text[:300]}" for who, text in lines)
    return [
        {"role": "system", "content":
            f"Summarise the earlier part of a conversation with {name}, a home AI, in 2 to 4 plain sentences: "
            "what was asked, decided or promised, and anything still open. Only what was said; no guesses. "
            "Fold in the previous summary if there is one. JSON only."},
        {"role": "user", "content": (f"Previous summary: {previous}\n\n" if previous else "") + talk},
    ]


class Jobs:
    def __init__(self, settings, brain, work, harness, *, bus=None, knowledge=None):
        self.settings = settings
        self.brain = brain
        self.work = work
        self.harness = harness
        self.bus = bus
        self.knowledge = knowledge
        self.last_index = 0.0
        self._stop = asyncio.Event()

    def _idle(self) -> bool:
        engine = self.brain.engine
        return engine.active is None and engine.queued == 0

    async def _json(self, name: str, user: str, messages, schema, max_tokens: int) -> dict:
        turn = Turn(kind="background", user=user)
        extra = {"response_format": {"type": "json_schema", "json_schema": {"name": name, "schema": schema}}}
        raw = await self.brain.engine.complete(turn, messages, max_tokens=max_tokens, temperature=0.2, extra=extra)
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise TypeError("not an object")
        return data

    def _notice(self, text: str, **more) -> None:
        if self.bus is None:
            return
        self.bus.publish(NOTICE_TOPIC, json.dumps({"text": text, "ts": time.time(), "by": "cortana", **more}),
                         retain=False)

    # ── queueing helpers ──────────────────────────────────────────────────
    def queue_summaries(self, now: float | None = None) -> int:
        """Queue a summary for each recent session whose unsummarised talk runs past the history window."""
        if not self.settings.summaries:
            return 0
        now = time.time() if now is None else now
        keep = 2 * self.settings.history_turns
        store = self.brain.store
        with store._lock:
            rows = store._db.execute(
                "SELECT s.id, COUNT(m.id), MAX(m.id) FROM sessions s JOIN messages m ON m.session_id=s.id "
                "WHERE s.last_active > ? GROUP BY s.id", (now - 3 * 86400,)).fetchall()
            origins = {sid: derived_origin([r[0] for r in store._db.execute(
                "SELECT origin FROM messages WHERE session_id=? AND role='user'", (sid,))])
                for sid, _n, _last in rows}
        queued = 0
        for sid, count, _last in rows:
            if count <= keep + 4:
                continue
            done = self.work.summary(sid)
            upto_needed = self._cut(sid, keep)
            if upto_needed is None or (done and done[0] >= upto_needed):
                continue
            if self.work.add_job("summary", {"session": sid}, unique=sid,
                                 origin=origins.get(sid, "unknown")) is not None:
                queued += 1
        return queued

    def _cut(self, sid: str, keep: int) -> int | None:
        """Id of the newest message that is older than the history window."""
        store = self.brain.store
        with store._lock:
            row = store._db.execute("SELECT id FROM messages WHERE session_id=? ORDER BY id DESC LIMIT 1 OFFSET ?",
                                    (sid, keep)).fetchone()
        return None if row is None else int(row[0])

    # ── running ───────────────────────────────────────────────────────────
    def _record(self, job, result: str) -> None:
        """One actions row per job outcome (actor ``job``, Phase 7), and the
        research promise loop closed when the job reaches a terminal state.
        A retry is recorded as the failure it was; the loop stays open."""
        origin = getattr(job, "origin", "unknown")
        payload = job.payload if isinstance(job.payload, dict) else {}
        intent = str(payload.get("task") or payload.get("ask") or
                     payload.get("session") or job.kind)
        log_action(self.work, actor="job", person=job.owner or "", intent=intent,
                   task=job.kind, result=result, origin=origin, settings=self.settings)
        if not result.startswith(("put back", "failed:")):
            try:
                self.work.close_open_loop(ref=f"job:{job.id}")
            except Exception:
                logger.exception("open loop close failed")

    async def run_once(self) -> str:
        if not self._idle():
            return "busy"
        if self.knowledge is not None and self.knowledge.vault is not None and self.knowledge.vault.ok \
                and time.time() - self.last_index > 600:
            self.last_index = time.time()
            done = await asyncio.to_thread(self.knowledge.vault.index_some)
            if done["indexed"] or done["removed"]:
                logger.info("vault index: %s", done)
            if done["pending"]:
                self.last_index = 0.0  # more to do next tick
        job = await asyncio.to_thread(self.work.next_job)
        if job is None:
            return "idle"
        try:
            if job.kind == "skill":
                result = await self._skill(job.payload, origin=getattr(job, "origin", "unknown"))
            elif job.kind == "summary":
                result = await self._summary(job.payload)
            elif job.kind == "research":
                result = await self._research(job.payload, job.owner,
                                              origin=getattr(job, "origin", "unknown"))
            else:
                result = f"unknown job kind {job.kind}"
                await asyncio.to_thread(self.work.finish_job, job.id, result, failed=True)
                self._record(job, result)
                return result
        except (TurnPreempted, TurnRejected) as exc:
            await asyncio.to_thread(self.work.finish_job, job.id, retry=True)
            result = f"put back: {type(exc).__name__}"
            self._record(job, result)
            return result
        except (LLMError, ValueError, TypeError, KeyError) as exc:
            logger.info("job %s %s failed: %s", job.id, job.kind, exc)
            await asyncio.to_thread(self.work.finish_job, job.id, retry=True)
            result = f"failed: {exc}"
            self._record(job, result)
            return result
        await asyncio.to_thread(self.work.finish_job, job.id, result)
        self._record(job, result)
        logger.info("job %s %s: %s", job.id, job.kind, result[:120])
        return result

    async def run(self, interval_s: float = 20.0) -> None:
        """The idle lane: one job at a time, only when nobody is talking to her."""
        last_queue = 0.0
        while not self._stop.is_set():
            try:
                if time.time() - last_queue > 600:
                    last_queue = time.time()
                    await asyncio.to_thread(self.queue_summaries)
                state = await self.run_once()
                pause = 2.0 if state not in ("busy", "idle") else interval_s
            except Exception:  # a bad job must never stop the lane
                logger.exception("job lane failed")
                pause = interval_s
            try:
                await asyncio.wait_for(self._stop.wait(), pause)
            except asyncio.TimeoutError:
                pass

    def stop(self) -> None:
        self._stop.set()

    async def _skill(self, payload: dict, origin: str = "unknown") -> str:
        steps = payload.get("steps") or []
        if len(steps) < 2:
            return "too few steps"
        data = await self._json("skill", "skill-writer", skill_prompt(payload.get("ask", ""), steps),
                                SKILL_SCHEMA, 160)
        if not data.get("worth") or len(str(data.get("when", ""))) < 8 or len(str(data.get("steps", ""))) < 8:
            return "not worth a skill"
        sid = await asyncio.to_thread(self.work.add_skill, str(data["name"]), str(data["when"]), str(data["steps"]),
                                      [s["tool"] for s in steps], origin=origin)
        return f"skill {sid}: {data['name']}"

    async def _summary(self, payload: dict) -> str:
        sid = payload["session"]
        keep = 2 * self.settings.history_turns
        cut = self._cut(sid, keep)
        if cut is None:
            return "nothing to fold"
        prev = self.work.summary(sid)
        since = prev[0] if prev else 0
        store = self.brain.store
        with store._lock:
            rows = store._db.execute(
                "SELECT role, speaker, content, origin FROM messages WHERE session_id=? AND id>? AND id<=? "
                "ORDER BY id", (sid, since, cut)).fetchall()
        if not rows:
            return "nothing new"
        name = self.settings.assistant_name
        lines = [(name if r[0] == "assistant" else r[1].capitalize(), r[2]) for r in rows][-40:]
        origin = derived_origin([r[3] for r in rows if r[0] == "user"])
        data = await self._json("summary", "summariser", summary_prompt(name, prev[1] if prev else "", lines),
                                SUMMARY_SCHEMA, 220)
        text = " ".join(str(data.get("summary", "")).split())
        if len(text) < 12:
            raise ValueError("empty summary")
        await asyncio.to_thread(self.work.set_summary, sid, cut, text, origin=origin)
        return f"summary for {sid} up to {cut}"

    async def _research(self, payload: dict, owner: str, origin: str = "unknown") -> str:
        task = str(payload.get("task", ""))
        who = payload.get("participants") or [owner or self.settings.mind_owner]
        session = Session(f"job-{int(time.time())}", tuple(sorted(who)), time.time(), time.time(), is_new=True)
        run = await self.harness.run(task, owner or who[0], session, "background", [], origin=origin)
        block = found_block(run) or "## What you found\nNothing."
        messages = [
            {"role": "system", "content":
                f"You are {self.settings.assistant_name}. Write the result of a background job for "
                f"{(owner or who[0]).capitalize()} in 1 to 3 short sentences, using only what was found. If nothing "
                "useful was found, say so plainly. JSON only.\n\n" + block},
            {"role": "user", "content": f"The job: {task}"},
        ]
        data = await self._json("answer", "research", messages, ANSWER_SCHEMA, 200)
        answer = " ".join(str(data.get("answer", "")).split())
        if not answer:
            raise ValueError("empty answer")
        if accept(origin):
            await asyncio.to_thread(self.work.add_note, owner or who[0], f"Looked into: {task}. {answer}",
                                    source="research", origin=origin)
        else:
            # A job queued before Phase 5 reads origin "unknown": deliver the answer
            # by notice, but don't mint a note whose provenance we can't state.
            logger.warning("research job origin %r: answer noticed, note not saved", origin)
        self._notice(f"About {task[:60]}: {answer}", kind="research", owner=owner)
        return answer


class Clock:
    """Rings due timers. One query a second; a timer is marked fired before the notice goes out."""

    def __init__(self, work, bus, *, tz: str, clock=time.time):
        self.work = work
        self.bus = bus
        self.tz = tz
        self.clock = clock
        self._stop = asyncio.Event()

    def ring_due(self, now: float | None = None) -> list[str]:
        now = self.clock() if now is None else now
        said = []
        for t in self.work.due_timers(now):
            self.work.mark_fired(t.id, now)
            late = now - t.due
            text = (f"Reminder for {t.owner.capitalize()}: {t.label}." if t.label not in ("timer", "")
                    else f"{t.owner.capitalize()}, your timer is done.")
            if late > 300:
                text += " (Sorry, that's late: I was offline when it was due.)"
            if self.bus is not None:
                self.bus.publish(NOTICE_TOPIC, json.dumps({"text": text, "ts": now, "by": "cortana", "kind": "timer",
                                                           "owner": t.owner, "timer": t.id}), retain=False)
            log_action(self.work, actor="clock", person=t.owner, intent=t.label,
                       task="timer", result=text, now=now)
            logger.info("timer %s rang: %s", t.id, text)
            said.append(text)
        return said

    async def run(self) -> None:
        while not self._stop.is_set():
            try:
                await asyncio.to_thread(self.ring_due)
            except Exception:
                logger.exception("timer clock failed")
            try:
                await asyncio.wait_for(self._stop.wait(), 1.0)
            except asyncio.TimeoutError:
                pass

    def stop(self) -> None:
        self._stop.set()
