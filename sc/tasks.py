"""The generic task registry (Phase 3): what Cortana can do, as data.

One declarative record per task — name, router description, arg schema, tier
(auto|confirm|never), who may ask (owner|household|anyone), executor (KEEP
script | catalog action | Orin API | python handler), monitor spec, completion
notice, room default — is the single definition the rules parsers, the model
router (sc/tools.py, sc/harness.py), the persona capabilities line
(sc/persona.py) and the tier/who checks all read. A new capability is a
registry entry plus, usually, one KEEP script in Home Assistant
(deploy/home-assistant/README.md documents the pattern once); it is not a new
parser code path scattered through the brain.

Execution is uniform (plan section 3.5): parse (the existing rules parsers
stay as front-ends; the model router gets an enum of offered task names) ->
enabled/tier/who/arg checks in code here -> pending-action confirmation when
the tier says confirm -> executor dispatch -> optional monitor -> completion
notice -> the honest note the reply is built from. The model cannot talk its
way up a tier or into a task that is disabled, never-tier, or not for the
person asking: those tasks are not offered to it at all, and a direct call is
refused in words. KEEP's automation remains the second allowlist gate in HA.

Migration without behaviour change: speak (Phase 1), request_media (Phase 2)
and house scenes (sc/home.py) are registry entries whose executors call the
same code as before. request_media keeps its own richer confirmation (title
echo, choice list) inside sc/requests.py — ``confirm_mode="handler"`` — while
a plain confirm-tier task gets the generic pending action here
(``confirm_mode="pending"``, the default), reusing the same
``pending_actions`` table, expiry and yes/no words as Phase 2.

Roles come from config: ``task_owner`` (default: ``requests_owner``, else
``mind_owner``, else "jack"), ``task_household`` and ``task_anyone`` (named
guests; an unlisted speaker is also "anyone", so migrated anyone-tier tasks
keep working for whoever holds a token — list household members to unlock
household tasks for them). ``tasks_disabled`` / ``tasks_enabled`` (an
allowlist when non-empty) switch tasks off; a disabled task is not offered,
not claimed in the capabilities line, and refused honestly when asked for by
name. ``tasks_who`` overrides a task's who, e.g. ``["speak:household"]`` to
tighten who may speak through the speakers. Unknown names in any of these
are a startup error, never silently ignored.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field

from sc.home import NOT_SCENES, Command
from sc.requests import MediaRequest, answer_kind
from sc.selfmodel import log_action
from sc.speak import ROOMS, SpeakRequest, room_for
from sc.speak import SCRIPT as SPEAK_SCRIPT

log = logging.getLogger("sc.tasks")

TIERS = ("auto", "confirm", "never")
WHOS = ("owner", "household", "anyone")
EXECUTOR_KINDS = ("keep_script", "catalog_action", "orin_api", "python", "none")
NOTICES = ("speak", "notify", "silent")
MODEL_ROLES = ("chat", "vision", "decision")
PENDING_PREFIX = "task:"
# KEEP scripts for the Phase 3 tasks. Assumed names: Jack creates them from
# deploy/home-assistant/; until they are in KEEP's catalog she says the task
# isn't set up and sends nothing (the speak pattern).
SHOPPING_SCRIPT = "script.keep_shopping_add"
TAPLINE_SCRIPT = "script.keep_tapline_routine"


def _obj(props: dict, required: list[str]) -> dict:
    return {"type": "object", "properties": props, "required": required,
            "additionalProperties": False}


@dataclass(frozen=True)
class Executor:
    """Where a task actually happens. Concrete kinds only, no plugin system:

    keep_script     a KEEP script entity, called over sc/home/cmd with the
                    task's args as its fields (target = the script id);
    catalog_action  one action on an entity KEEP's catalog lists (target =
                    the action, e.g. "script.turn_on" for a scene);
    orin_api        an API on the Orin itself (target = the service name;
                    dispatched to a python handler, kept distinct so the
                    registry says where the work happens);
    python          a handler in this module (target = handler name);
    none            never-tier only: there is deliberately no way to run it.
    """

    kind: str
    target: str = ""


@dataclass(frozen=True)
class Monitor:
    """What watches the task after it starts: none, or a watch-job spec."""

    kind: str = "none"          # none | watch
    detail: str = ""            # e.g. "download: queue + item state, ready notice"


@dataclass(frozen=True)
class Task:
    name: str
    description: str            # for the model router (the tool purpose line)
    capability: str             # persona phrase; only claimed when enabled+available
    args: dict                  # JSON schema (type object), grammar for the router
    tier: str = "auto"          # auto | confirm | never
    who: str = "anyone"         # owner | household | anyone
    executor: Executor = Executor("python")
    monitor: Monitor = Monitor()
    notice: str = "silent"      # speak | notify | silent (completion notice)
    room_default: str = ""      # "" = speak_default_room config
    confirm_mode: str = "pending"   # pending | handler (confirm tier only)
    confirm_prompt: str = ""    # format string over args, for pending confirms
    route: str = ""             # harness route kind; "" = not routed by words
    tool: bool = True           # offered to the model router as a typed tool
    cannot: str = ""            # persona "cannot" phrase when not available
    model_role: str = "chat"    # chat | vision | decision (Phase 9 swap routing)


# The registry. Order is the order capabilities are claimed in. Descriptions
# and schemas for speak/request_media are the Phase 1/2 tool definitions,
# moved here unchanged so the router sees exactly what it saw before.
TASKS: tuple[Task, ...] = (
    Task(
        name="speak",
        description=("speak a short message through a house speaker in a named room "
                     "(tell the lounge dinner's ready); only when the person asked for "
                     "a message to be spoken there, never for a question"),
        capability=("speak a message through the house speakers by room when someone asks "
                    "(for example, tell the lounge dinner's ready)"),
        args=_obj({"room": {"type": "string", "enum": ["", *ROOMS]},
                   "message": {"type": "string", "maxLength": 240}},
                  ["room", "message"]),
        tier="auto", who="anyone",
        executor=Executor("python", "speak"),
        notice="silent", route="speak",
        cannot="speak through the house speakers (that isn't set up in Home Assistant yet)",
    ),
    Task(
        name="request_media",
        description=("request a movie or TV download through Radarr/Sonarr (download/get/grab "
                     "a title Jack doesn't have yet); it confirms the exact title and year with "
                     "Jack before anything downloads, and announces when ready; owner only, "
                     "never for a question about downloading"),
        capability=("download movies and TV shows for Jack through Radarr/Sonarr, always "
                    "confirming the exact title and year first, then watch the download and "
                    "announce when it is ready"),
        args=_obj({"title": {"type": "string", "maxLength": 120},
                   "kind": {"type": "string", "enum": ["movie", "series", "either"]},
                   "year": {"type": "integer"}, "season": {"type": "integer"},
                   "room": {"type": "string", "enum": ["", *ROOMS]}},
                  ["title", "kind", "year", "season", "room"]),
        tier="confirm", who="owner",
        executor=Executor("orin_api", "request_media"),
        monitor=Monitor("watch", "download: Radarr/Sonarr queue + item state, "
                                 "exactly one ready/failed/stalled notice"),
        notice="speak", confirm_mode="handler", route="request",
        cannot="download movies or shows (Radarr/Sonarr requests aren't set up yet)",
    ),
    Task(
        name="house_scene",
        description="run one of KEEP's house scenes by name (movie mode, goodnight)",
        capability="run KEEP's house scenes by name",
        args=_obj({"entity": {"type": "string", "maxLength": 80},
                   "name": {"type": "string", "maxLength": 80}},
                  ["entity", "name"]),
        tier="auto", who="anyone",
        executor=Executor("catalog_action", "script.turn_on"),
        notice="silent", tool=False,   # scenes are picked by rules/decide, not the router
    ),
    Task(
        name="shopping_add",
        description=("add one item to the house shopping list (add milk to the shopping "
                     "list); only when the person asked for it to go on the list"),
        capability="add items to the house shopping list",
        args=_obj({"item": {"type": "string", "maxLength": 80}}, ["item"]),
        tier="auto", who="household",
        executor=Executor("keep_script", SHOPPING_SCRIPT),
        notice="silent", route="shopping",
        cannot="add to the shopping list (that isn't set up in Home Assistant yet)",
    ),
    Task(
        name="bins_reminder",
        description=("speak the bins reminder from Home Assistant through a house speaker "
                     "(remind the house about the bins); only when asked, never invent "
                     "which bin or which night"),
        capability=("speak the bins reminder from Home Assistant through a house speaker "
                    "when someone asks"),
        args=_obj({"room": {"type": "string", "enum": ["", *ROOMS]}}, ["room"]),
        tier="auto", who="household",
        executor=Executor("python", "bins_reminder"),
        notice="speak", route="bins",
        cannot="speak the bins reminder (Home Assistant doesn't publish the bins yet)",
    ),
    Task(
        name="tapline_routine",
        description=("run a Tapline routine by name through Home Assistant (run the "
                     "morning routine on Tapline); household only, only when asked"),
        capability="run Tapline routines by name through Home Assistant",
        args=_obj({"routine": {"type": "string", "maxLength": 80}}, ["routine"]),
        # Auto, not confirm: running a named routine is reversible, household-
        # gated, and the KEEP script allowlists routine names in HA (where
        # Tapline's main-only rule is enforced). Documented in runbook §25.
        tier="auto", who="household",
        executor=Executor("keep_script", TAPLINE_SCRIPT),
        notice="notify", route="tapline",
        cannot="run Tapline routines (that isn't set up in Home Assistant yet)",
    ),
    Task(
        name="look_at_camera",
        description=("look at one allowlisted house camera and describe what is there "
                     "(what's at the front door, look at the driveway camera); only "
                     "cameras Jack listed in vision_cameras, household only"),
        capability="look at the cameras Jack allowlisted and describe what she sees",
        args=_obj({"camera": {"type": "string", "maxLength": 60},
                   "question": {"type": "string", "maxLength": 200},
                   "room": {"type": "string", "enum": ["", *ROOMS]}},
                  ["camera", "question", "room"]),
        tier="auto", who="household",
        executor=Executor("python", "look_at_camera"),
        notice="speak", model_role="vision",
        cannot="look at cameras (none are allowlisted yet; Jack names them in vision_cameras)",
    ),
    # Never tier: registered so the refusal is data, not prompt. Not offered
    # to the model, not claimed as a capability, no executor exists.
    Task(
        name="unlock_door",
        description="unlock a door (never by voice or model; Jack does this himself)",
        capability="",
        args=_obj({}, []),
        tier="never", who="owner",
        executor=Executor("none"), tool=False,
    ),
    Task(
        name="disable_alarm",
        description="disable the alarm (never by voice or model; Jack does this himself)",
        capability="",
        args=_obj({}, []),
        tier="never", who="owner",
        executor=Executor("none"), tool=False,
    ),
    Task(
        name="delete_media",
        description="delete media or files (never by voice or model; Jack does this himself)",
        capability="",
        args=_obj({}, []),
        tier="never", who="owner",
        executor=Executor("none"), tool=False,
    ),
)

TASK_NAMES = tuple(t.name for t in TASKS)


# ── validation ───────────────────────────────────────────────────────────

_ARG_TYPES = ("string", "integer", "number", "boolean")


def _validate_task(task: Task) -> None:
    if not re.fullmatch(r"[a-z][a-z0-9_]*", task.name or ""):
        raise ValueError(f"task name must be snake_case, got {task.name!r}")
    if not task.description.strip():
        raise ValueError(f"task {task.name}: description is required (the router reads it)")
    if task.tier not in TIERS:
        raise ValueError(f"task {task.name}: tier must be one of {TIERS}, got {task.tier!r}")
    if task.who not in WHOS:
        raise ValueError(f"task {task.name}: who must be one of {WHOS}, got {task.who!r}")
    if task.model_role not in MODEL_ROLES:
        raise ValueError(f"task {task.name}: model_role must be one of {MODEL_ROLES}, "
                         f"got {task.model_role!r}")
    if task.notice not in NOTICES:
        raise ValueError(f"task {task.name}: notice must be one of {NOTICES}, got {task.notice!r}")
    if task.executor.kind not in EXECUTOR_KINDS:
        raise ValueError(f"task {task.name}: executor kind must be one of {EXECUTOR_KINDS}, "
                         f"got {task.executor.kind!r}")
    if task.tier == "never" and task.executor.kind != "none":
        raise ValueError(f"task {task.name}: a never-tier task must have no executor")
    if task.tier != "never" and task.executor.kind == "none":
        raise ValueError(f"task {task.name}: only a never-tier task may have no executor")
    if task.executor.kind == "keep_script" and not task.executor.target.startswith("script."):
        raise ValueError(f"task {task.name}: keep_script target must be a script entity, "
                         f"got {task.executor.target!r}")
    if task.executor.kind in ("catalog_action", "orin_api", "python") and not task.executor.target:
        raise ValueError(f"task {task.name}: {task.executor.kind} executor needs a target")
    if task.monitor.kind not in ("none", "watch"):
        raise ValueError(f"task {task.name}: monitor kind must be none|watch")
    if task.confirm_mode not in ("pending", "handler"):
        raise ValueError(f"task {task.name}: confirm_mode must be pending|handler")
    if task.room_default and task.room_default not in ROOMS:
        raise ValueError(f"task {task.name}: room_default must be a known room, "
                         f"got {task.room_default!r}")
    if task.tier != "never" and not task.capability.strip():
        raise ValueError(f"task {task.name}: capability phrase is required "
                         "(she may only claim what is registered)")
    schema = task.args
    if not isinstance(schema, dict) or schema.get("type") != "object" \
            or not isinstance(schema.get("properties"), dict):
        raise ValueError(f"task {task.name}: args must be a JSON-schema object")
    props = schema["properties"]
    for req in schema.get("required") or []:
        if req not in props:
            raise ValueError(f"task {task.name}: required arg {req!r} is not in properties")
    for arg, spec in props.items():
        if not isinstance(spec, dict) or spec.get("type") not in _ARG_TYPES:
            raise ValueError(f"task {task.name}: arg {arg!r} type must be one of {_ARG_TYPES}")
        enum = spec.get("enum")
        if enum is not None and (not isinstance(enum, list) or not enum
                                 or not all(isinstance(v, str) for v in enum)):
            raise ValueError(f"task {task.name}: arg {arg!r} enum must be a non-empty list of strings")
        if "maxLength" in spec and not (isinstance(spec["maxLength"], int) and spec["maxLength"] > 0):
            raise ValueError(f"task {task.name}: arg {arg!r} maxLength must be a positive int")


def validate_tasks(tasks: tuple[Task, ...] | list[Task]) -> None:
    """Registry validation: every record well-formed, names and routes unique."""
    seen: set[str] = set()
    routes: set[str] = set()
    for task in tasks:
        _validate_task(task)
        if task.name in seen:
            raise ValueError(f"duplicate task name {task.name!r}")
        seen.add(task.name)
        if task.route:
            if task.route in routes:
                raise ValueError(f"duplicate task route {task.route!r} ({task.name})")
            routes.add(task.route)


validate_tasks(TASKS)   # the shipped registry must always validate


def check_args(task: Task, args: dict) -> str:
    """Why these args don't fit the task's schema, or "". Checked in code on
    every path (rules, router, pending resolution), not just by the grammar."""
    if not isinstance(args, dict):
        return f"the arguments for {task.name} weren't readable"
    props = task.args["properties"]
    for key in args:
        if key not in props:
            return f"{key!r} isn't an argument {task.name} takes"
    for req in task.args.get("required") or []:
        if req not in args or args[req] is None:
            return f"{task.name} needs a {req}"
    for key, value in args.items():
        spec = props[key]
        kind = spec["type"]
        if kind == "string" and not isinstance(value, str):
            return f"{task.name}'s {key} must be text"
        if kind == "integer" and (not isinstance(value, int) or isinstance(value, bool)):
            return f"{task.name}'s {key} must be a whole number"
        if kind == "number" and (not isinstance(value, (int, float))
                                 or isinstance(value, bool)):
            return f"{task.name}'s {key} must be a number"
        if kind == "boolean" and not isinstance(value, bool):
            return f"{task.name}'s {key} must be true or false"
        if spec.get("enum") is not None and value not in spec["enum"]:
            return f"{task.name}'s {key} must be one of {', '.join(repr(v) for v in spec['enum'])}"
        if isinstance(value, str) and spec.get("maxLength") and len(value) > spec["maxLength"]:
            return f"{task.name}'s {key} is over {spec['maxLength']} characters"
    return ""


# ── the registry, bound to config ────────────────────────────────────────

@dataclass
class TaskContext:
    """Everything an executor may touch, passed in per call (brain/tools build
    it from what exists right now; tests build it from fakes)."""

    person: str
    settings: object = None         # sc.config.Settings (duck-typed)
    home: object = None             # sc.home.HomeControl
    speaker: object = None          # sc.speak.Speaker
    requests: object = None         # sc.requests.RequestService
    work: object = None             # sc.workspace.WorkStore (pending actions)
    wait: float = 4.0               # seconds to wait for HA to confirm
    now: float | None = None
    source: str = "dictated"        # dictated | tool | proactive (speak guardrails)
    volume: float | None = None     # speak: requested volume from the rules parser
    media_request: object = None    # request_media: the rules parser's MediaRequest
    origin: str = "owner"           # turn origin; test/unknown write no actions row
    intent: str = ""                # what was asked, in the person's words (actions log)
    swap: object = None             # sc.modelswap.SwapManager (Phase 9 role borrows)
    llm: object = None              # sc.llm.LLMClient (vision/decision completions)
    remember: object = None         # callable(text) -> store an observation in memory


@dataclass
class TaskOutcome:
    ok: bool
    note: str                       # what really happened, for the reply prompt
    data: dict = field(default_factory=dict)
    pending: bool = False           # a confirmation is waiting on this person
    play_query: str = ""            # request_media already-have offer accepted


class Registry:
    """The task records plus the config that switches and gates them."""

    def __init__(self, settings=None, tasks: tuple[Task, ...] = TASKS):
        validate_tasks(tasks)
        self.settings = settings
        self.tasks = tuple(tasks)
        self._by_name = {t.name: t for t in self.tasks}
        s = settings
        self.owner = str(getattr(s, "task_owner", "") or getattr(s, "requests_owner", "")
                         or getattr(s, "mind_owner", "") or "jack").lower()
        self.household = {str(p).lower() for p in getattr(s, "task_household", ()) or ()}
        self.anyone = {str(p).lower() for p in getattr(s, "task_anyone", ()) or ()}
        self._disabled = self._names(getattr(s, "tasks_disabled", ()), "tasks_disabled")
        self._enabled_only = self._names(getattr(s, "tasks_enabled", ()), "tasks_enabled")
        self._who_overrides: dict[str, str] = {}
        for entry in getattr(s, "tasks_who", ()) or ():
            name, sep, who = str(entry).partition(":")
            name, who = name.strip(), who.strip().lower()
            if not sep or name not in self._by_name or who not in WHOS:
                raise ValueError(f"tasks_who entries must look like 'speak:household' with a "
                                 f"known task and who, got {entry!r}")
            self._who_overrides[name] = who

    def _names(self, raw, what: str) -> set[str]:
        names = {str(n).strip() for n in raw or () if str(n).strip()}
        unknown = names - set(self._by_name)
        if unknown:
            raise ValueError(f"{what} names unknown tasks {sorted(unknown)}; "
                             f"known tasks: {', '.join(self._by_name)}")
        return names

    # -- definitions -------------------------------------------------------
    def get(self, name: str) -> Task | None:
        return self._by_name.get(name)

    def who(self, task: Task) -> str:
        return self._who_overrides.get(task.name, task.who)

    def enabled(self, task: Task) -> bool:
        if task.name in self._disabled:
            return False
        if self._enabled_only and task.name not in self._enabled_only:
            return False
        # The Phase 1/2 feature flags still gate their tasks, as before.
        if task.name == "speak" and not bool(getattr(self.settings, "speak", True)):
            return False
        return not (task.name == "request_media" and not bool(getattr(self.settings, "requests", True)))

    def role(self, person: str) -> str:
        """owner | household | anyone. An unlisted speaker is anyone (a guest
        with a token); household tasks need the person listed in config."""
        p = (person or "").lower()
        if p == self.owner:
            return "owner"
        if p in self.household:
            return "household"
        return "anyone"

    def may_ask(self, task: Task, person: str) -> bool:
        who = self.who(task)
        role = self.role(person)
        if who == "anyone":
            return True
        if who == "household":
            return role in ("owner", "household")
        return role == "owner"

    def offered(self, person: str) -> list[Task]:
        """Tasks the model router may be offered for this person: registered,
        enabled, not never-tier, and this person may ask. Availability (the
        KEEP script in the catalog, Radarr keys) is checked by the caller,
        which knows what is connected right now."""
        return [t for t in self.tasks
                if t.tool and t.tier != "never" and self.enabled(t) and self.may_ask(t, person)]

    def capability_lines(self, person: str, available: set[str]) -> tuple[list[str], list[str]]:
        """(can, cannot) persona phrases generated from the registry: she only
        claims a task that is registered, enabled, for this person, and whose
        executor is available right now. A registered task that isn't
        available earns its honest cannot phrase instead."""
        can: list[str] = []
        cannot: list[str] = []
        for task in self.tasks:
            if task.tier == "never" or not task.capability:
                continue
            if not self.may_ask(task, person):
                continue
            if self.enabled(task) and task.name in available:
                can.append(task.capability)
            elif task.cannot:
                cannot.append(task.cannot)
        return can, cannot

    # -- execution ---------------------------------------------------------
    async def run(self, name: str, args: dict, ctx: TaskContext, *,
                  confirmed: bool = False) -> TaskOutcome:
        """The uniform execution path. Every refusal is a plain note saying
        nothing happened; the executor's own note says what did. Every outcome
        — refusal, confirmation asked, executor result — is one actions row
        (actor ``task``, Phase 7), whoever fronted it (rules, tool, pending
        yes), so no caller logs it again."""
        outcome = await self._run(name, args, ctx, confirmed=confirmed)
        log_action(ctx.work, actor="task", person=ctx.person,
                   intent=ctx.intent or f"{name} {args}", task=name,
                   entity=str(outcome.data.get("entity") or outcome.data.get("target") or ""),
                   result=outcome.note, now=ctx.now, origin=ctx.origin,
                   settings=self.settings)
        return outcome

    async def _run(self, name: str, args: dict, ctx: TaskContext, *,
                   confirmed: bool = False) -> TaskOutcome:
        task = self.get(name)
        if task is None:
            return TaskOutcome(False, f"I don't have a task called '{name}', so nothing was done.")
        if task.tier == "never":
            return TaskOutcome(False, f"I can't {task.description.split(' (')[0]} — that's "
                                      f"never something I do by voice or model, so nothing "
                                      f"was done. {self.owner.capitalize()} does that himself.")
        if not self.enabled(task):
            return TaskOutcome(False, f"That task ({task.name}) is switched off in my "
                                      f"config, so I can't do it and nothing was done.")
        if not self.may_ask(task, ctx.person):
            who = self.who(task)
            if who == "owner":
                why = f"Only {self.owner.capitalize()} can ask me to do that"
            else:
                why = "Only the household can ask me to do that"
            return TaskOutcome(False, f"{why}, so nothing was done.")
        bad = check_args(task, args)
        if bad:
            return TaskOutcome(False, f"I couldn't do that: {bad}, so nothing was done.")
        if task.tier == "confirm" and task.confirm_mode == "pending" and not confirmed:
            return self._ask_confirm(task, args, ctx)
        log.info("task %s by %s (%s): %s", task.name, ctx.person, ctx.source, args)
        return await _dispatch(self, task, args, ctx)

    def _ask_confirm(self, task: Task, args: dict, ctx: TaskContext) -> TaskOutcome:
        if ctx.work is None:
            return TaskOutcome(False, "I can't ask for confirmation right now (no workspace "
                                      "to keep it in), so nothing was done.")
        try:
            prompt = task.confirm_prompt.format(**args) if task.confirm_prompt \
                else f"{task.description}?"
        except (KeyError, IndexError):
            prompt = f"{task.description}?"
        expiry = float(getattr(self.settings, "tasks_confirm_expiry_s", 300) or 300)
        now = time.time() if ctx.now is None else ctx.now
        ctx.work.add_pending(ctx.person.lower(), PENDING_PREFIX + task.name, dict(args),
                             prompt, expires=now + expiry, now=now)
        return TaskOutcome(True, prompt + " Say yes to go ahead, no to cancel; "
                                          "nothing happens until you say yes.",
                           data={"task": task.name}, pending=True)

    async def handle_pending_turn(self, text: str, ctx: TaskContext) -> TaskOutcome | None:
        """Resolve a live generic pending confirmation from this person, or
        None to carry on with the turn. Only ``task:`` pendings are touched —
        request_media's own pendings belong to sc/requests.py — and only the
        person who was asked can answer. A yes runs the task (tier/who/enabled
        re-checked); a no cancels; any other turn cancels first, then proceeds
        (the caller continues with the turn as usual)."""
        if ctx.work is None:
            return None
        now = time.time() if ctx.now is None else ctx.now
        pending = ctx.work.live_pending(ctx.person.lower(), now=now)
        if pending is None:
            expired = ctx.work.recently_expired_pending(ctx.person.lower(), now=now)
            if expired is not None and expired.task.startswith(PENDING_PREFIX) \
                    and answer_kind(text):
                ctx.work.resolve_pending(expired.id, "expired-acknowledged", now=now)
                note = ("That confirmation had expired, so nothing was "
                        "done. Ask me again if you still want it.")
                log_action(ctx.work, actor="task", person=ctx.person, intent=text,
                           task=expired.task[len(PENDING_PREFIX):], result=note,
                           now=now, origin=ctx.origin, settings=self.settings)
                return TaskOutcome(False, note)
            return None
        if not pending.task.startswith(PENDING_PREFIX):
            return None
        kind = answer_kind(text)
        if kind == "yes":
            ctx.work.resolve_pending(pending.id, "yes", now=now)
            return await self.run(pending.task[len(PENDING_PREFIX):], dict(pending.args),
                                  ctx, confirmed=True)
        if kind == "no":
            ctx.work.resolve_pending(pending.id, "no", now=now)
            note = "Okay, cancelled. Nothing was done."
            log_action(ctx.work, actor="task", person=ctx.person, intent=text,
                       task=pending.task[len(PENDING_PREFIX):], result=note,
                       now=now, origin=ctx.origin, settings=self.settings)
            return TaskOutcome(True, note)
        if kind == "choice":
            return TaskOutcome(True, "That's the one thing I asked about: " + pending.prompt
                                     + " Say yes to go ahead, or no to cancel.",
                               pending=True)
        ctx.work.resolve_pending(pending.id, "cancelled", now=now)
        log_action(ctx.work, actor="task", person=ctx.person, intent=text,
                   task=pending.task[len(PENDING_PREFIX):],
                   result="Pending confirmation cancelled by a different ask; "
                          "nothing was done.", now=now, origin=ctx.origin,
                   settings=self.settings)
        return None


def registry_for(settings) -> Registry:
    return Registry(settings)


# ── executors (concrete dispatch) ────────────────────────────────────────

def _catalog(ctx: TaskContext):
    home = ctx.home
    return home.catalog if home is not None else None


def _script_present(ctx: TaskContext, script: str) -> bool:
    cat = _catalog(ctx)
    return cat is not None and any(i.id == script for i in cat.of("script"))


async def _run_keep_script(task: Task, args: dict, ctx: TaskContext,
                           what: str, data: dict) -> TaskOutcome:
    """One KEEP script call over sc/home/cmd, honest about every failure.
    Without the script in KEEP's catalog nothing is sent (the speak pattern)."""
    script = task.executor.target
    if ctx.home is None:
        return TaskOutcome(False, f"Home Assistant isn't connected, so I couldn't {what}. "
                                  "(home_control needs to be on.)")
    if _catalog(ctx) is None:
        return TaskOutcome(False, f"Home Assistant hasn't sent a fresh catalog, so I can't "
                                  f"tell whether that's set up; I didn't {what}.")
    if not _script_present(ctx, script):
        return TaskOutcome(False, f"That isn't set up in Home Assistant yet ({script} isn't "
                                  f"in KEEP's catalog), so I didn't {what}.")
    note = await ctx.home.run(Command(script, script, what, data), ctx.person, ctx.wait)
    return TaskOutcome(note.startswith("Done:"), note, data={"task": task.name, **data})


async def _dispatch(reg: Registry, task: Task, args: dict, ctx: TaskContext) -> TaskOutcome:
    kind, target = task.executor.kind, task.executor.target
    if kind == "keep_script":
        if task.name == "shopping_add":
            item = " ".join(str(args["item"]).split())
            return await _run_keep_script(task, args, ctx,
                                          f"add {item} to the shopping list",
                                          {"item": item, "by": ctx.person.lower()})
        if task.name == "tapline_routine":
            routine = " ".join(str(args["routine"]).split())
            return await _run_keep_script(task, args, ctx,
                                          f"run the Tapline routine '{routine}'",
                                          {"routine": routine, "by": ctx.person.lower()})
        return await _run_keep_script(task, args, ctx, task.description, dict(args))
    if kind == "catalog_action":
        return await _catalog_action(task, args, ctx)
    handler = _HANDLERS.get(target)
    if handler is None:   # registry validation can't know handler names; fail honest
        return TaskOutcome(False, f"That task ({task.name}) has no executor wired up, "
                                  "so nothing was done.")
    return await handler(reg, task, args, ctx)


async def _catalog_action(task: Task, args: dict, ctx: TaskContext) -> TaskOutcome:
    """house_scene: run a scene KEEP's catalog lists. The entity must be a
    catalog script and not a tool script (NOT_SCENES), re-checked here even
    though the rules parser already picked it from the catalog."""
    entity = str(args.get("entity", ""))
    name = str(args.get("name", "") or entity)
    if ctx.home is None:
        return TaskOutcome(False, f"Home Assistant isn't connected, so '{name}' was NOT run.")
    cat = _catalog(ctx)
    if cat is None:
        return TaskOutcome(False, f"Home Assistant hasn't sent a fresh catalog, so "
                                  f"'{name}' was NOT run.")
    if entity in NOT_SCENES or not any(i.id == entity for i in cat.of("script")):
        return TaskOutcome(False, f"'{name}' isn't a scene KEEP lets me run, so nothing "
                                  "was changed.")
    note = await ctx.home.run(Command(task.executor.target, entity, name), ctx.person, ctx.wait)
    return TaskOutcome(note.startswith("Done:"), note,
                       data={"task": task.name, "entity": entity})


async def _do_speak(reg: Registry, task: Task, args: dict, ctx: TaskContext) -> TaskOutcome:
    speaker = ctx.speaker
    if speaker is None:
        return TaskOutcome(False, "Speaking through the house speakers isn't set up, "
                                  "so nothing was said.")
    message = " ".join(str(args.get("message", "")).split())
    room = room_for(str(args.get("room", ""))) or str(args.get("room", "")) \
        or task.room_default or speaker.default_room
    request = SpeakRequest(room=room, message=message, source=ctx.source,
                           volume=ctx.volume)
    cat = _catalog(ctx)
    presence = cat.anyone_home if cat is not None else None
    note = await speaker.speak(ctx.home, request, ctx.person, ctx.wait,
                               now=ctx.now, presence=presence)
    return TaskOutcome(note.startswith("Done:"), note,
                       data={"task": task.name, "room": request.room,
                             "target": request.entity,
                             "speak_via": speaker.speak_via(request.room)})


async def _do_request_media(reg: Registry, task: Task, args: dict,
                            ctx: TaskContext) -> TaskOutcome:
    """Phase 2 unchanged: sc/requests.py owns lookup, its confirm echo (the
    handler confirm_mode), the add and the watch. The registry has already
    checked tier/who/enabled; the service re-checks owner/config itself."""
    requests = ctx.requests
    if requests is None:
        return TaskOutcome(False, "Movie/TV requests aren't set up, so nothing was downloaded.")
    if isinstance(ctx.media_request, MediaRequest):
        req = ctx.media_request    # the rules parser's record, passed through whole
    else:
        title = " ".join(str(args.get("title", "")).split())[:120]
        if len(title) < 2:
            return TaskOutcome(False, "I need the title to download, so nothing was downloaded.")
        kind = str(args.get("kind") or "either")
        if kind not in ("movie", "series", "either"):
            kind = "either"
        year, season = args.get("year") or None, args.get("season") or None
        req = MediaRequest(title=title, kind=kind,
                           year=int(year) if str(year).isdigit() else None,
                           season=int(season) if str(season).isdigit() else None,
                           room=str(args.get("room") or ""))
    outcome = await requests.start(req, ctx.person, now=ctx.now)
    return TaskOutcome(outcome.ok, outcome.note,
                       data={"task": task.name, "title": req.title, "kind": req.kind},
                       pending=outcome.ok, play_query=outcome.play_query)


def bins_message(ctx: TaskContext) -> str:
    """The bins words from Home Assistant, or "" when HA doesn't publish them.
    A catalog item whose id or name mentions bins (sensor.keep_bins and
    friends): its state is the message when it reads like one, else its title.
    Never invented: no entity, no message, honest refusal by the caller."""
    cat = _catalog(ctx)
    if cat is None:
        return ""
    for item in cat.items:
        if item.domain == "script":
            continue
        hay = f"{item.id} {item.name}".lower()
        if "bin" not in hay:
            continue
        state = " ".join(str(item.state or "").split())
        if state and state.lower() not in ("unknown", "unavailable", "off", "none", ""):
            if len(state.split()) >= 3 or state[0].isdigit():
                return state if state.endswith((".", "!")) else state + "."
            return f"Bins: {state}."
        title = " ".join(str(item.title or "").split())
        if title:
            return title if title.endswith((".", "!")) else title + "."
    return ""


async def _do_bins(reg: Registry, task: Task, args: dict, ctx: TaskContext) -> TaskOutcome:
    message = bins_message(ctx)
    if not message:
        return TaskOutcome(False, "Home Assistant doesn't publish the bins to me yet "
                                  "(no bins entity in KEEP's catalog), so I don't know "
                                  "which bin or which night and nothing was said.")
    room = str(args.get("room", "")) or task.room_default
    return await _do_speak(reg, task, {"room": room, "message": message}, ctx)


SNAPSHOT_SCRIPT = "script.keep_cortana_snapshot"


async def _do_look_at_camera(reg: Registry, task: Task, args: dict,
                             ctx: TaskContext) -> TaskOutcome:
    """Phase 9 vision: allowlisted camera -> HA snapshot -> swap to the VLM ->
    describe -> memory + spoken answer -> swap back (idle tick). The allowlist
    ships empty; a camera Jack hasn't listed is refused before anything runs,
    and the model cannot widen it."""
    from pathlib import Path

    from sc.modelswap import SwapError, describe_snapshot, find_camera, parse_cameras

    settings = ctx.settings
    try:
        cameras = parse_cameras(getattr(settings, "vision_cameras", ()) or ())
    except ValueError as exc:
        return TaskOutcome(False, f"The camera allowlist is misconfigured ({exc}), "
                                  "so I didn't look at anything.")
    if not cameras:
        return TaskOutcome(False, "I can't look at any cameras yet: Jack hasn't "
                                  "allowlisted one (vision_cameras in sc.toml is empty), "
                                  "so nothing was looked at.")
    camera = find_camera(cameras, str(args.get("camera", "")))
    if camera is None:
        names = ", ".join(c.name for c in cameras)
        return TaskOutcome(False, f"That camera isn't one Jack allowlisted for me "
                                  f"(I can look at: {names}), so I didn't look.")
    if ctx.swap is None or ctx.llm is None:
        return TaskOutcome(False, "Vision isn't wired up yet (no swap manager), "
                                  "so I didn't look.")
    # Snapshot via the KEEP script (deploy/home-assistant/script.keep_cortana_snapshot.yaml):
    # HA saves a JPEG to the shared snapshot dir; we read the file it names.
    snap_dir = Path(str(getattr(settings, "vision_snapshot_dir", "/var/lib/sc/snapshots")))
    filename = f"{camera.entity.split('.', 1)[-1]}.jpg"
    outcome = await _run_keep_script(
        Task(name=task.name, description=task.description, capability=task.capability,
             args=task.args, executor=Executor("keep_script", SNAPSHOT_SCRIPT)),
        {}, ctx, f"take a snapshot of the {camera.name} camera",
        {"entity_id": camera.entity, "filename": filename})
    if not outcome.ok:
        return outcome
    try:
        jpeg = (snap_dir / filename).read_bytes()
    except OSError:
        return TaskOutcome(False, f"Home Assistant said it took the {camera.name} snapshot "
                                  f"but I couldn't read it from {snap_dir} (shared path "
                                  "not set up yet?), so I didn't see anything.")
    if not jpeg.startswith(b"\xff\xd8"):
        return TaskOutcome(False, f"The {camera.name} snapshot wasn't a JPEG, "
                                  "so I didn't look at it.")
    question = " ".join(str(args.get("question", "")).split())

    async def look() -> str:
        return await describe_snapshot(ctx.llm, jpeg, camera.name, question)

    try:
        seen = await ctx.swap.borrow(task.model_role, look, during_turn=True)
    except SwapError as exc:
        return TaskOutcome(False, f"I couldn't switch to my vision model ({exc}), "
                                  "so I didn't see anything; chat is unaffected.")
    except Exception as exc:  # noqa: BLE001 - LLM unavailable/timeout: honest refusal
        return TaskOutcome(False, f"I looked at the {camera.name} camera but the vision "
                                  f"model didn't answer ({type(exc).__name__}), "
                                  "so I can't say what's there.")
    note = f"Looking at the {camera.name} camera: {seen}"
    if ctx.remember is not None:
        try:
            ctx.remember(note)
        except Exception:
            log.exception("vision observation memory write failed")
    room = str(args.get("room", "")) or task.room_default
    if room and ctx.speaker is not None:
        await _do_speak(reg, task, {"room": room, "message": seen[:240]}, ctx)
    return TaskOutcome(True, note, data={"task": task.name, "camera": camera.entity,
                                         "model_role": task.model_role})


_HANDLERS = {
    "speak": _do_speak,
    "request_media": _do_request_media,
    "bins_reminder": _do_bins,
    "look_at_camera": _do_look_at_camera,
}


def available_tasks(ctx: TaskContext) -> set[str]:
    """Which registered tasks' executors are actually there right now, for the
    capabilities line and the router: KEEP scripts in the catalog, the speak
    script plus a bins entity, Radarr/Sonarr configured, scenes listed."""
    out: set[str] = set()
    cat = _catalog(ctx)
    if cat is not None:
        scripts = {i.id for i in cat.of("script")}
        if SPEAK_SCRIPT in scripts and ctx.speaker is not None and ctx.speaker.enabled:
            out.add("speak")
            if bins_message(ctx):
                out.add("bins_reminder")
        if SHOPPING_SCRIPT in scripts:
            out.add("shopping_add")
        if TAPLINE_SCRIPT in scripts:
            out.add("tapline_routine")
        if any(i.id not in NOT_SCENES for i in cat.of("script")):
            out.add("house_scene")
    if ctx.requests is not None and ctx.requests.configured_any():
        out.add("request_media")
    # Vision is available only with a non-empty allowlist, the snapshot script
    # in KEEP's catalog, and a swap manager wired (Phase 9).
    from sc.modelswap import parse_cameras
    try:
        cameras = parse_cameras(getattr(ctx.settings, "vision_cameras", ()) or ())
    except ValueError:
        cameras = ()
    if cameras and ctx.swap is not None and _script_present(ctx, SNAPSHOT_SCRIPT):
        out.add("look_at_camera")
    return out


# ── rules front-ends for the new tasks ───────────────────────────────────
# The migrated tasks keep their Phase 1/2 parsers (sc/speak.py, sc/requests.py,
# sc/home.py). These small parsers are the new tasks' front-ends, in the same
# rules-first style: questions never act, and a miss falls through to the
# model router, which is offered the task only when it is enabled and the
# person may ask.

_POLITE = re.compile(
    r"^(?:(?:hey|ok|okay|yo)[, ]+)?(?:cortana[, ]+)?"
    r"(?:(?:can|could|would|will) you\s+|please\s+)*",
    re.IGNORECASE,
)
_QUESTION = re.compile(
    r"^(?:is|are|was|were|what|whats|what's|which|who|whos|who's|why|how|when|where|does|did|has|have)\b",
    re.IGNORECASE,
)


def _clean(text: str) -> str:
    t = _POLITE.sub("", text.strip(), count=1).strip()
    return re.sub(r"\s+please[.! ]*$", "", t, flags=re.IGNORECASE).strip()


_SHOPPING = (
    re.compile(r"^(?:add|put)\s+(?P<item>.+?)\s+(?:to|on)\s+(?:the\s+|my\s+|our\s+)?"
               r"shopping\s+list[.! ]*$", re.IGNORECASE),
    re.compile(r"^shopping\s+list[:,]?\s+(?:add\s+)?(?P<item>.+?)[.! ]*$", re.IGNORECASE),
)


def parse_shopping(text: str) -> dict | None:
    t = _clean(text)
    if not t or _QUESTION.match(t):
        return None
    for pattern in _SHOPPING:
        m = pattern.match(t)
        if m:
            item = " ".join(m.group("item").split()).strip(" ,\"'")
            item = re.sub(r"^(?:some|a|an|the)\s+", "", item, flags=re.IGNORECASE) \
                if len(item.split()) > 1 else item
            if 2 <= len(item) <= 80 and item.lower() not in ("it", "that", "something"):
                return {"item": item}
    return None


_BINS = re.compile(
    r"^(?:remind\s+(?:the\s+house|everyone|everybody|us|me)\s+about\s+(?:the\s+)?bins?"
    r"|(?:tell|announce|say|broadcast)\b[^.?!]{0,40}\bbins?\b[^.?!]{0,30}"
    r"|bins?\s+(?:reminder|night|announcement)"
    r"|remind\s+the\s+house\s+it'?s\s+bins?\s+night)"
    r"(?:\s+(?:in|to)\s+(?:the\s+)?[a-z ]{3,20})?[.! ]*$",
    re.IGNORECASE,
)


def parse_bins(text: str, default_room: str = "") -> dict | None:
    """A bins-reminder ask with no dictated message of its own. "Tell the
    lounge the bins go out tonight" is dictated speech and the speak parser
    (which runs first) owns it; this catches the asks that need HA's data."""
    t = _clean(text)
    if not t or _QUESTION.match(t):
        return None
    if not _BINS.match(t):
        return None
    room = ""
    for word in sorted(ROOMS, key=len, reverse=True):
        if re.search(rf"\b(?:in|to)\s+(?:the\s+)?{re.escape(word)}\b", t, re.IGNORECASE):
            room = word
            break
    return {"room": room or default_room}


_TAPLINE = (
    re.compile(r"^(?:run|start|do)\s+(?:the\s+)?(?P<routine>.+?)\s+"
               r"(?:tapline\s+)?routine(?:\s+on\s+tapline)?[.! ]*$", re.IGNORECASE),
    re.compile(r"^(?:run|start|do)\s+(?:the\s+)?tapline\s+routine\s+"
               r"(?P<routine>.+?)[.! ]*$", re.IGNORECASE),
    re.compile(r"^tapline[:,]?\s+(?:run\s+)?(?:the\s+)?(?P<routine>.+?)[.! ]*$",
               re.IGNORECASE),
)


def parse_tapline(text: str) -> dict | None:
    t = _clean(text)
    if not t or _QUESTION.match(t):
        return None
    for pattern in _TAPLINE:
        m = pattern.match(t)
        if m:
            routine = " ".join(m.group("routine").split()).strip(" ,\"'")
            routine = re.sub(r"\s+routine$", "", routine, flags=re.IGNORECASE)
            if 2 <= len(routine) <= 80 and routine.lower() not in ("it", "that", "a"):
                return {"routine": routine}
    return None


_NEW_PARSERS = (
    ("shopping_add", parse_shopping),
    ("bins_reminder", parse_bins),
    ("tapline_routine", parse_tapline),
)


def parse_new_task(text: str) -> tuple[str, dict] | None:
    """(task name, args) the rules clearly ask for, or None."""
    for name, parser in _NEW_PARSERS:
        args = parser(text)
        if args is not None:
            return name, args
    return None


def wants_new_task(text: str) -> str:
    """The harness route kind for a new-task ask, or "". Rules found it, or
    the words carry the task's nouns (shopping list / bins / tapline) with an
    action verb, so the router gets offered the tool."""
    found = parse_new_task(text)
    if found is not None:
        task = next(t for t in TASKS if t.name == found[0])
        return task.route
    t = _clean(text)
    if not t or _QUESTION.match(t):
        return ""
    if re.search(r"\bshopping\s+list\b", t, re.IGNORECASE) \
            and re.search(r"\b(?:add|put|write)\b", t, re.IGNORECASE):
        return "shopping"
    if re.search(r"\btapline\b", t, re.IGNORECASE) \
            and re.search(r"\b(?:run|start|do)\b", t, re.IGNORECASE):
        return "tapline"
    if re.search(r"\bbins?\b", t, re.IGNORECASE) \
            and re.search(r"\b(?:remind|announce|tell|say)\b", t, re.IGNORECASE):
        return "bins"
    return ""


def route_needs() -> dict[str, tuple[str, ...]]:
    """Harness route kind -> tool names that satisfy it, from the registry."""
    return {t.route: (t.name,) for t in TASKS if t.route and t.tool}
