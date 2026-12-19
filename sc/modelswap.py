"""Multi-model swapping (Phase 9): one resident model, roles that borrow it.

The Orin Nano 8 GB serves one model at a time (sc-llm). Chat is the resident
role. A task that needs another role (vision today, decision later) asks the
:class:`SwapManager` for that role; the manager swaps via the existing
model-picker loopback API (which runs ``sc-model use`` with its test answer
and rollback — reused, not reimplemented), the task runs, and the manager
swaps back to the resident chat model when the queue empties or after
``model_swap_idle_s``.

Rules that keep chat safe:

* never swap while a conversation turn is active — the request queues;
* one swap at a time, FIFO; a second request for the role already resident
  (or already queued ahead) does not swap twice;
* swap-back is automatic and also queued behind any waiting role request, so
  back-to-back vision tasks don't bounce the model;
* a failed swap (picker unreachable, model missing, sc-model rolled back)
  leaves the resident model in place and says so plainly — the task fails
  honest, chat keeps working.

Vision (:func:`describe_snapshot`) and decision triage (:class:`DecisionTriage`)
live here too: both are "borrow the model, ask one bounded question, give it
back". Camera access is allowlist-only and the allowlist ships empty: Jack
names the cameras Cortana may look at, nobody else widens it. Decision triage
is off by default; rules stay the default heartbeat triage until the benchmark
harness (tools/decision_bench.py) shows the small model beating them.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from dataclasses import dataclass, field

log = logging.getLogger("sc.modelswap")

ROLES = ("chat", "vision", "decision")
# Plain household wording for the dashboard (Phase 8 rule: no jargon).
ROLE_STATUS = {
    "chat": "Ready to talk",
    "vision": "Cortana is looking…",
    "decision": "Cortana is thinking it over…",
}


def parse_role_models(raw) -> dict[str, str]:
    """``["vision:qwen3-vl-2b", ...]`` -> {role: model_id}. Bad entries are a
    startup error, never silently ignored (the tasks_who pattern)."""
    out: dict[str, str] = {}
    for entry in raw or ():
        role, sep, model = str(entry).partition(":")
        role, model = role.strip().lower(), model.strip()
        if not sep or role not in ROLES or not model:
            raise ValueError(
                f"model_roles entries must look like 'vision:qwen3-vl-2b' with a role in "
                f"{ROLES}, got {entry!r}")
        if role in out:
            raise ValueError(f"model_roles names role {role!r} twice")
        out[role] = model
    return out


@dataclass
class SwapState:
    resident_role: str = "chat"
    resident_model: str = ""
    busy: bool = False            # a swap is in flight
    queued: list[str] = field(default_factory=list)   # roles waiting, FIFO
    last_swap_at: float = 0.0
    last_swap: str = ""           # "chat -> vision (qwen3-vl-2b)" for the dashboard
    status: str = ROLE_STATUS["chat"]

    def payload(self) -> dict:
        """Dashboard attributes (sc/apps.py merges these into sensor.cortana_status)."""
        return {
            "model_role": self.resident_role,
            "model_status": self.status,
            "last_model_swap": self.last_swap,
            "model_swap_queued": list(self.queued),
        }


class SwapError(Exception):
    """A swap could not happen; the resident model is untouched."""


class PickerClient:
    """The model-picker loopback API (sc/modelpicker.py): GET /models,
    POST /use {"id"}. The picker owns sc-model, its test answer and rollback."""

    def __init__(self, base_url: str = "http://127.0.0.1:8773", *,
                 timeout_s: float = 900.0, poll_s: float = 2.0, http=None):
        self.base_url = base_url.rstrip("/")
        self.timeout_s = timeout_s
        self.poll_s = poll_s
        self._http = http       # tests inject an async callable(method, path, body) -> dict

    async def _call(self, method: str, path: str, body: dict | None = None) -> dict:
        if self._http is not None:
            return await self._http(method, path, body)
        import aiohttp
        async with aiohttp.ClientSession() as session, session.request(method, self.base_url + path, json=body,
                                   timeout=aiohttp.ClientTimeout(total=10)) as resp:
            if resp.status >= 400:
                raise SwapError(f"model picker said no ({resp.status})")
            return await resp.json()

    async def snapshot(self) -> dict:
        return await self._call("GET", "/models")

    async def use(self, model_id: str) -> None:
        """Swap and wait until the picker reports it resident and not busy."""
        snap = await self.snapshot()
        if snap.get("current") == model_id and not snap.get("busy"):
            return
        if model_id not in {m.get("id") for m in snap.get("models") or []}:
            raise SwapError(f"model {model_id!r} isn't installed on the Orin yet")
        await self._call("POST", "/use", {"id": model_id})
        deadline = time.monotonic() + self.timeout_s
        while time.monotonic() < deadline:
            await asyncio.sleep(self.poll_s)
            snap = await self.snapshot()
            if not snap.get("busy"):
                if snap.get("current") == model_id:
                    return
                raise SwapError(str(snap.get("status") or f"swap to {model_id} failed"))
        raise SwapError(f"swap to {model_id} timed out")


class SwapManager:
    """Queues role requests, swaps one at a time, swaps back to chat.

    ``turn_active`` is a callable the brain supplies; while it returns True no
    swap starts (a swap mid-turn would kill the answer being generated).
    ``swapper`` is anything with ``async use(model_id)`` (PickerClient live,
    a fake in tests)."""

    def __init__(self, settings=None, *, swapper=None, turn_active=None, clock=None):
        s = settings
        self.enabled = bool(getattr(s, "model_swap", True))
        self.role_models = parse_role_models(getattr(s, "model_roles", ()))
        self.chat_model = str(getattr(s, "model_chat_id", "") or "huihui-qwen3-4b")
        self.role_models.setdefault("chat", self.chat_model)
        self.idle_s = float(getattr(s, "model_swap_idle_s", 120.0))
        self.swapper = swapper or PickerClient(
            str(getattr(s, "model_picker_url", "") or "http://127.0.0.1:8773"))
        self.turn_active = turn_active or (lambda: False)
        self._clock = clock or time.monotonic
        self.state = SwapState(resident_model=self.role_models["chat"])
        self._lock = asyncio.Lock()
        self._holders = 0                 # tasks currently borrowing a role
        self._idle_since: float | None = None

    def model_for(self, role: str) -> str:
        if role not in ROLES:
            raise SwapError(f"unknown model role {role!r}")
        model = self.role_models.get(role, "")
        if not model:
            raise SwapError(f"no {role} model is configured (model_roles in sc.toml)")
        return model

    async def acquire(self, role: str, *, during_turn: bool = False) -> None:
        """Make ``role``'s model resident. Chat is the resident default: a
        chat acquire only swaps back if another role is resident."""
        model = self.model_for(role)
        if not self.enabled and role != "chat":
            raise SwapError("model swapping is off (model_swap in sc.toml)")
        async with self._lock:
            if self.state.resident_role == role:
                self._holders += 1
                self._idle_since = None
                return
            self.state.queued.append(role)
            try:
                # Never swap mid-generation. A task borrow passes during_turn:
                # generation is already paused awaiting the tool result, so
                # swapping then is the designed chat pause, not an interruption.
                while self.turn_active() and not during_turn:
                    await asyncio.sleep(0.25)
                self.state.busy = True
                self.state.status = f"Switching to {role}…"
                prev = self.state.resident_role
                await self.swapper.use(model)
            except BaseException:
                if role in self.state.queued:
                    self.state.queued.remove(role)
                self.state.busy = False
                self.state.status = ROLE_STATUS[self.state.resident_role]
                raise
            self.state.queued.remove(role)
            self.state.busy = False
            self.state.resident_role = role
            self.state.resident_model = model
            self.state.last_swap_at = self._clock()
            self.state.last_swap = f"{prev} -> {role} ({model})"
            self.state.status = ROLE_STATUS[role]
            self._holders += 1
            self._idle_since = None
            log.info("model swap: %s", self.state.last_swap)

    def release(self, role: str) -> None:
        """A borrower finished. Swap-back happens in :meth:`tick` once the
        queue is empty and the idle timeout passes (immediately when the
        queue is empty and idle_s is 0)."""
        if self._holders > 0:
            self._holders -= 1
        if self._holders == 0 and self.state.resident_role != "chat":
            self._idle_since = self._clock()

    async def tick(self) -> bool:
        """Swap back to chat when due. Called by the brain's idle loop;
        returns True if a swap happened. Never swaps mid-turn or while a
        role request is queued or borrowed."""
        if (self.state.resident_role == "chat" or self._holders > 0
                or self.state.queued or self.state.busy or self.turn_active()):
            return False
        if self._idle_since is None:
            self._idle_since = self._clock()
            return False
        if self._clock() - self._idle_since < self.idle_s:
            return False
        await self.acquire("chat")
        self.release("chat")
        return True

    async def borrow(self, role: str, fn, *, during_turn: bool = False):
        """Acquire ``role``, run ``await fn()``, release. The one-call shape
        tasks use; swap-back is left to tick/idle so back-to-back tasks of
        the same role don't bounce."""
        await self.acquire(role, during_turn=during_turn)
        try:
            return await fn()
        finally:
            self.release(role)


# ── vision ────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Camera:
    entity: str                   # HA entity, e.g. camera.front_door
    name: str                     # what Jack calls it, e.g. "front door"
    trigger_entities: tuple[str, ...] = ()   # motion/person entities (selective inference)


def parse_cameras(raw) -> tuple[Camera, ...]:
    """``["front door:camera.front_door", "driveway:camera.driveway:binary_sensor.driveway_person"]``
    -> cameras. Ships empty: no camera is lookable-at until Jack lists it."""
    out: list[Camera] = []
    seen: set[str] = set()
    for entry in raw or ():
        parts = [p.strip() for p in str(entry).split(":")]
        if len(parts) < 2 or not parts[0] or not parts[1].startswith("camera."):
            raise ValueError(
                "vision_cameras entries must look like 'front door:camera.front_door' "
                f"(optional :trigger_entity,...), got {entry!r}")
        name = parts[0].lower()
        if name in seen:
            raise ValueError(f"vision_cameras names {name!r} twice")
        seen.add(name)
        triggers = tuple(t for t in parts[2:] if t)
        out.append(Camera(entity=parts[1], name=name, trigger_entities=triggers))
    return tuple(out)


def find_camera(cameras: tuple[Camera, ...], asked: str) -> Camera | None:
    asked = (asked or "").strip().lower()
    for cam in cameras:
        if asked in (cam.name, cam.entity):
            return cam
    return None


VISION_PROMPT = (
    "You are Cortana looking at a snapshot from the {name} camera at Jack's house. "
    "Answer in one or two plain sentences: what is there, anyone present, anything "
    "unusual. If the image is unclear, say so. Do not invent detail you cannot see."
)


async def describe_snapshot(llm, jpeg: bytes, camera_name: str, question: str = "") -> str:
    """One bounded vision question against the resident VLM (llama-server
    OpenAI shape with an image_url data URI — libmtmd). ``llm`` needs
    ``async complete(messages, max_tokens) -> str``; tests fake it."""
    prompt = VISION_PROMPT.format(name=camera_name)
    if question.strip():
        prompt += f" Jack asked: {question.strip()[:200]}"
    b64 = base64.b64encode(jpeg).decode("ascii")
    messages = [{"role": "user", "content": [
        {"type": "text", "text": prompt},
        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
    ]}]
    text = (await llm.complete(messages, max_tokens=160)).strip()
    if not text:
        raise SwapError("the vision model looked but said nothing")
    return text[:600]


# ── decision triage (flagged off; rules stay default) ────────────────────

@dataclass(frozen=True)
class Decision:
    act: bool
    score: float                  # 0..1 confidence it is worth acting/speaking
    reason: str


def parse_decision(text: str) -> Decision:
    """The small model must answer JSON {"act": bool, "score": 0..1,
    "reason": "..."}; anything else is a no with score 0 (fail quiet)."""
    try:
        start, end = text.index("{"), text.rindex("}") + 1
        data = json.loads(text[start:end])
        return Decision(act=bool(data.get("act")),
                        score=max(0.0, min(1.0, float(data.get("score") or 0.0))),
                        reason=str(data.get("reason") or "")[:200])
    except (ValueError, TypeError):
        return Decision(act=False, score=0.0, reason="unreadable decision answer")


DECISION_PROMPT = (
    "You triage house events for Cortana. Given the event, answer ONLY JSON: "
    '{"act": true/false, "score": 0.0-1.0, "reason": "short"}. '
    "act=true only if it is worth interrupting Jack about now."
)


class DecisionTriage:
    """Bounded yes/no + score from the decision-role model. Only runs when
    ``decision_triage`` is on in sc.toml; the caller keeps the rules answer
    as the default and this can only ever be compared/logged until the
    benchmark says otherwise."""

    def __init__(self, settings=None, *, manager: SwapManager | None = None, llm=None):
        self.enabled = bool(getattr(settings, "decision_triage", False))
        self.threshold = float(getattr(settings, "decision_threshold", 0.85))
        self.manager = manager
        self.llm = llm

    async def triage(self, event: str) -> Decision | None:
        """None when disabled — the caller uses rules, unchanged."""
        if not self.enabled:
            return None
        if self.manager is None or self.llm is None:
            raise SwapError("decision triage is on but no swap manager/model is wired")

        async def ask() -> Decision:
            text = await self.llm.complete(
                [{"role": "system", "content": DECISION_PROMPT},
                 {"role": "user", "content": event[:500]}], max_tokens=80)
            decision = parse_decision(text)
            # The threshold gates in code, not in the model: a yes below it is a no.
            if decision.act and decision.score < self.threshold:
                return Decision(act=False, score=decision.score,
                                reason=f"below threshold: {decision.reason}")
            return decision

        return await self.manager.borrow("decision", ask)
