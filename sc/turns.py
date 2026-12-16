"""One generation at a time, voice first.

The Orin has one GPU and runs llama-server with ``--parallel 1``. The turn engine
serialises generations and enforces the turn rules:

* a voice turn must start within ``voice_queue_s`` (default 2 s) or it is dropped
  with a spoken apology; a chat turn may wait ``chat_queue_s``;
* a voice turn pre-empts whatever is running. A pre-empted chat turn that had
  not produced any text yet is retried once automatically; otherwise (and for
  an older voice turn) the reply ends early;
* any turn can be cancelled by id (barge-in, client disconnect);
* first-token and total deadlines come from the LLM client;
* ``background`` turns (sc-feed writing posts) run only when nobody is talking:
  a voice or chat turn pre-empts one at once, and it starts over afterwards
  (up to ``background_retries`` times). They never stream to a person.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

from sc.llm import LLMCancelled, LLMClient, StreamStats

logger = logging.getLogger("sc.turns")

KINDS = ("voice", "chat", "background")
_PRIORITY = {"voice": 0, "chat": 1, "background": 2}


class TurnRejected(Exception):
    """The turn could not start in time (queue deadline)."""


class TurnPreempted(Exception):
    """A voice turn took the model after this chat turn had started replying."""


@dataclass
class Turn:
    kind: str
    user: str
    id: str = field(default_factory=lambda: "t-" + uuid.uuid4().hex[:16])
    created: float = field(default_factory=time.monotonic)
    cancel: asyncio.Event = field(default_factory=asyncio.Event)
    reason: str | None = None
    status: str = "queued"  # queued, running, completed, cancelled, failed, rejected
    stats: StreamStats = field(default_factory=StreamStats)
    agent: object | None = None  # sc.harness.AgentRun when the tools ran for this turn
    unknown: bool = False        # a question about the speaker that nothing stored answers (sc/memory_gate.py)

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise ValueError(f"turn kind must be one of {KINDS}")

    def stop(self, reason: str) -> None:
        if self.reason is None:
            self.reason = reason
        self.cancel.set()


@dataclass(frozen=True)
class Limits:
    queue_s: float
    first_token_s: float
    total_s: float
    max_tokens: int


class TurnEngine:
    def __init__(self, llm: LLMClient, limits: dict[str, Limits], *, temperature: float,
                 background_retries: int = 4):
        missing = {"voice", "chat"} - set(limits)
        if missing:
            raise ValueError(f"limits missing for {sorted(missing)}")
        self.llm = llm
        self.limits = limits
        self.temperature = temperature
        self.background_retries = background_retries
        self._cond = asyncio.Condition()
        self._active: Turn | None = None
        self._waiting: list[tuple[int, int, Turn]] = []
        self._seq = itertools.count()
        self._turns: dict[str, Turn] = {}

    # ── introspection ─────────────────────────────────────────────────────
    @property
    def active(self) -> Turn | None:
        return self._active

    @property
    def queued(self) -> int:
        return len(self._waiting)

    def get(self, turn_id: str) -> Turn | None:
        return self._turns.get(turn_id)

    def cancel(self, turn_id: str, reason: str = "client") -> bool:
        turn = self._turns.get(turn_id)
        if turn is None or turn.status in {"completed", "cancelled", "failed", "rejected"}:
            return False
        turn.stop(reason)
        return True

    # ── scheduling ────────────────────────────────────────────────────────
    async def _acquire(self, turn: Turn) -> None:
        limit = self.limits[turn.kind].queue_s
        deadline = time.monotonic() + limit
        entry = (_PRIORITY[turn.kind], next(self._seq), turn)
        async with self._cond:
            self._waiting.append(entry)
            self._waiting.sort(key=lambda e: (e[0], e[1]))
            active = self._active
            # A new voice turn wins: over chat (which retries if it hadn't
            # replied yet) and over an older voice turn (the person has spoken
            # again, so the old one was abandoned, e.g. after a barge-in).
            # Any person's turn also wins over background work.
            if active is not None and (
                turn.kind == "voice" or _PRIORITY[active.kind] > _PRIORITY[turn.kind]
            ):
                logger.info("%s turn %s pre-empts %s turn %s", turn.kind, turn.id, active.kind, active.id)
                active.stop("preempted")
            try:
                while True:
                    if turn.cancel.is_set():
                        raise LLMCancelled("cancelled while queued")
                    if self._active is None and self._waiting and self._waiting[0][2] is turn:
                        self._waiting.pop(0)
                        self._active = turn
                        turn.status = "running"
                        return
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TurnRejected(f"{turn.kind} turn could not start within {limit:.1f}s")
                    try:
                        await asyncio.wait_for(self._cond.wait(), timeout=min(remaining, 0.25))
                    except asyncio.TimeoutError:
                        pass
            except BaseException:
                if entry in self._waiting:
                    self._waiting.remove(entry)
                    self._cond.notify_all()
                raise

    async def _release(self, turn: Turn) -> None:
        async with self._cond:
            if self._active is turn:
                self._active = None
            self._cond.notify_all()

    # ── running a turn ────────────────────────────────────────────────────
    def _register(self, turn: Turn) -> Limits:
        if turn.kind not in self.limits:
            raise ValueError(f"no limits configured for {turn.kind} turns")
        self._turns[turn.id] = turn
        if len(self._turns) > 512:
            for old in list(self._turns)[:256]:
                if self._turns[old].status not in {"queued", "running"}:
                    del self._turns[old]
        return self.limits[turn.kind]

    async def run(self, turn: Turn, messages: list[dict[str, str]]) -> AsyncIterator[str]:
        """Yield reply text. Raises TurnRejected, TurnPreempted, LLMCancelled,
        LLMTimeout or LLMUnavailable. ``turn.status`` is final afterwards."""
        if turn.kind == "background":
            raise ValueError("background turns use complete(), not run()")
        lim = self._register(turn)
        retried = False
        try:
            while True:
                try:
                    await self._acquire(turn)
                except TurnRejected:
                    turn.status = "rejected"
                    raise
                emitted = 0
                try:
                    async for delta in self.llm.stream(
                        messages,
                        max_tokens=lim.max_tokens,
                        temperature=self.temperature,
                        first_token_s=lim.first_token_s,
                        total_s=lim.total_s,
                        cancel=turn.cancel,
                        stats=turn.stats,
                    ):
                        emitted += 1
                        yield delta
                    turn.status = "completed"
                    return
                except LLMCancelled:
                    if turn.reason == "preempted":
                        if turn.kind == "chat" and emitted == 0 and not retried:
                            # Nothing reached the client yet: wait for the voice
                            # turn and start again, once.
                            retried = True
                            turn.reason = None
                            turn.cancel = asyncio.Event()
                            turn.stats = StreamStats()
                            turn.status = "queued"
                            continue
                        turn.status = "cancelled"
                        raise TurnPreempted("a spoken request took priority") from None
                    turn.status = "cancelled"
                    raise
                finally:
                    await self._release(turn)
        except BaseException:
            if turn.status in {"queued", "running"}:
                turn.status = "failed"
            raise

    async def complete(
        self,
        turn: Turn,
        messages: list[dict[str, str]],
        *,
        max_tokens: int | None = None,
        temperature: float | None = None,
        extra: dict | None = None,
    ) -> str:
        """Run a turn to the end and return the whole reply (no streaming to anyone).

        Mostly for ``background`` turns. The agent loop also uses it for its short planning steps inside a
        person's turn, with that turn's kind, so a step keeps the person's priority.

        A voice or chat turn pre-empts it at any point; the partial text is
        thrown away and the turn queues again, up to ``background_retries``
        times, then raises TurnPreempted. Raises TurnRejected if it can't start
        within its queue deadline, and LLMTimeout / LLMUnavailable / LLMError
        like :meth:`run`.
        """
        lim = self._register(turn)
        retries = self.background_retries if turn.kind == "background" else (1 if turn.kind == "chat" else 0)
        tokens = lim.max_tokens if max_tokens is None else max(1, min(max_tokens, lim.max_tokens))
        temp = self.temperature if temperature is None else temperature
        attempts = 0
        try:
            while True:
                try:
                    await self._acquire(turn)
                except TurnRejected:
                    turn.status = "rejected"
                    raise
                parts: list[str] = []
                try:
                    async for delta in self.llm.stream(
                        messages,
                        max_tokens=tokens,
                        temperature=temp,
                        first_token_s=lim.first_token_s,
                        total_s=lim.total_s,
                        cancel=turn.cancel,
                        stats=turn.stats,
                        extra=extra,
                    ):
                        parts.append(delta)
                    turn.status = "completed"
                    return "".join(parts)
                except LLMCancelled:
                    if turn.reason == "preempted" and attempts < retries:
                        attempts += 1
                        turn.reason = None
                        turn.cancel = asyncio.Event()
                        turn.stats = StreamStats()
                        turn.status = "queued"
                        continue
                    turn.status = "cancelled"
                    if turn.reason == "preempted":
                        raise TurnPreempted("pre-empted too many times") from None
                    raise
                finally:
                    await self._release(turn)
        except BaseException:
            if turn.status in {"queued", "running"}:
                turn.status = "failed"
            raise
