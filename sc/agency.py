"""Cortana deciding for herself, inside the fence KEEP already draws.

Two things, both with the one loaded model and grammar-constrained JSON:

* **decide**: when a message implies a house action the rule parsers didn't catch ("it's way too
  dark in here", "I'm off to bed", "the TV is too loud"), the model picks ONE tool from a list
  built from KEEP's catalog, or "nothing". The choice still goes through HomeControl.run, so KEEP's
  automation remains the allowlist and Home Assistant confirms or refuses it. One step, no loops.
* **heartbeat**: every ``heartbeat_interval_s`` inside its hours, while nobody is talking, she
  looks at the time, the house, presence, what the senses report, her open loops (timers due,
  downloads running or finished, research done) and her checklist (personality/heartbeat.md),
  and either stays quiet, says one short thing, or runs one trusted action. The notice goes out
  on MQTT (``sc/cortana/notice``) with ``kind``/``owner``/``priority``/``room``; it is spoken in
  that room only when the Phase 1 speak guardrails allow (say hours, daily cap, presence —
  nobody home or quiet hours means a notification, not speech; known occupancy routes it to
  an occupied room, unknown presence still allows, stale presence is unknown). She acts on her own only on
  TOOL ids listed in ``heartbeat_actions`` (``pause:media_player.…``, one exact action; a bare
  entity id trusts nothing), only quietening/stopping verbs, never House Mode, scenes, heating
  or locks, and only on a fresh catalog. Empty by default: she notices, she does not act, until
  Jack opts in per action. No private memories or facts go into the heartbeat, because nobody
  in particular is in the room.

The daily cap, the said-today list and the acted-today list persist in SQLite
(sc/workspace.py), so a restart neither resets the cap nor makes her repeat herself, and every
heartbeat/decide outcome is written to the actions log there — which is what "why did you do
that?" is answered from, never from the model's memory of itself.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from sc.home import NOT_SCENES, Catalog, Command, render_occupancy, render_presence
from sc.llm import LLMError
from sc.selfmodel import log_action as _selfmodel_log
from sc.turns import Turn, TurnPreempted, TurnRejected

logger = logging.getLogger("sc.agency")

NOTICE_TOPIC = "sc/cortana/notice"
MAX_TOOLS = 48

# The only verbs a heartbeat may ever be trusted with: quieten or stop something.
# Turning things on, resuming, House Mode, scenes (which can hide mode/heating/locks
# behind a name), heating and locks are not heartbeat actions, whatever config says.
HEARTBEAT_VERBS = frozenset({"pause", "quieter", "off", "light_off", "light_dim"})

# Indirect asks the rules don't parse. Only these (and the rules' own generic "sounded like a
# house command" miss) cost a model call, so ordinary chat stays as fast as before.
IMPLIED = re.compile(
    r"\b(?:too (?:dark|bright|loud|quiet|noisy)|can'?t (?:see|hear)|it'?s (?:dark|bright|loud)|"
    r"(?:i'?m|we'?re|heading|going|off) (?:to bed|to sleep|out|home)|(?:i'?m|we'?re) (?:back|home|leaving|off)|"
    r"bed ?time|good ?night|movie night|film night|wind(?:ing)? down|set the mood|"
    r"(?:make|get) it (?:dark|darker|brighter|quieter|louder|cosy|cozy))\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Tool:
    id: str
    label: str
    command: Command


def build_tools(cat: Catalog | None, settings=None) -> list[Tool]:
    """What she may do in one step, from KEEP's catalog (never anything KEEP doesn't list).

    Scenes are the registry's house_scene task (sc/tasks.py): disabled in
    config, they are not offered here either."""
    if cat is None:
        return []
    scenes_on = True
    if settings is not None:
        from sc.tasks import Registry

        reg = Registry(settings)
        scene_task = reg.get("house_scene")
        scenes_on = scene_task is not None and reg.enabled(scene_task)
    tools: list[Tool] = []
    for item in cat.of("script"):
        if not scenes_on or item.id in NOT_SCENES or item.id == "script.keep_play_movie":
            continue
        name = re.sub(r"^KEEP:\s*", "", item.name)
        tools.append(Tool(f"scene:{item.id}", f"run the scene {name}", Command("script.turn_on", item.id, name)))
    for mode in cat.modes:
        tools.append(Tool(f"mode:{mode}", f"set House Mode to {mode}",
                          Command("input_select.select_option", "input_select.house_mode",
                                  f"set House Mode to {mode}", {"option": mode})))
    for item in cat.of("light"):
        if item.state in ("unavailable", "unknown"):
            continue
        tools.append(Tool(f"light_on:{item.id}", f"turn on {item.name} (now {item.state or 'unknown'})",
                          Command("light.turn_on", item.id, f"turn on {item.name}")))
        tools.append(Tool(f"light_dim:{item.id}", f"dim {item.name} to 30%",
                          Command("light.turn_on", item.id, f"set {item.name} to 30%", {"brightness_pct": 30})))
        tools.append(Tool(f"light_off:{item.id}", f"turn off {item.name}",
                          Command("light.turn_off", item.id, f"turn off {item.name}")))
    for item in cat.of("media_player"):
        if item.state in ("", "unavailable", "unknown", "off"):
            continue
        where = f"{item.name} ({item.area or 'no room'}, {item.state})"
        if item.state == "playing":
            tools.append(Tool(f"pause:{item.id}", f"pause {where}",
                              Command("media_player.media_pause", item.id, f"pause {item.name}")))
            tools.append(Tool(f"quieter:{item.id}", f"turn down {where}",
                              Command("media_player.volume_down", item.id, f"turn down {item.name}")))
        if item.state == "paused":
            tools.append(Tool(f"resume:{item.id}", f"resume {where}",
                              Command("media_player.media_play", item.id, f"resume {item.name}")))
        tools.append(Tool(f"off:{item.id}", f"turn off {where}",
                          Command("media_player.turn_off", item.id, f"turn off {item.name}")))
    return tools[:MAX_TOOLS]


def decide_schema(tools: list[Tool], extra_choices: tuple[str, ...] = ()) -> dict:
    return {
        "type": "object",
        "properties": {
            "choice": {"type": "string", "enum": ["nothing", *extra_choices, *[t.id for t in tools]]},
            "why": {"type": "string", "maxLength": 80},
        },
        "required": ["choice", "why"],
    }


def decide_prompt(text: str, speaker: str, tools: list[Tool], house: str | None) -> list[dict[str, str]]:
    listed = "\n".join(f"- {t.id}: {t.label}" for t in tools)
    return [
        {"role": "system", "content":
            "You decide whether one house action fits what a person just said to their home AI. "
            "Pick exactly one choice id from the list, or \"nothing\". Pick an action only when the person "
            "clearly wants that change now, even if they said it indirectly (\"it's too dark\" -> a light on). "
            "When unsure, or when it's a question, small talk or about something else, pick \"nothing\". "
            "Answer with JSON only."},
        {"role": "user", "content": f"{house or ''}\n\nChoices:\n{listed}\n\n"
                                    f"{speaker.capitalize()} said: \"{text[:300]}\""},
    ]


def parse_choice(raw: str, tools: list[Tool]) -> tuple[Tool | None, str]:
    try:
        data = json.loads(raw)
        choice = str(data.get("choice", "nothing"))
        why = " ".join(str(data.get("why", "")).split())[:80]
    except (TypeError, ValueError, AttributeError):
        return None, ""
    tool = next((t for t in tools if t.id == choice), None)
    return tool, why


# ── heartbeat trust: tool ids, exactly ────────────────────────────────────

def trusted_tools(tools: list[Tool], configured) -> tuple[list[Tool], list[str]]:
    """The heartbeat's trusted subset of ``tools``, plus config entries that trust
    nothing (for a loud log line). Trust is per TOOL id (``pause:media_player.…``):
    listing a bare entity id (the pre-Phase-4 shape) grants no action at all —
    trusting a TV entity used to allow pause, quieter, resume and turn-off alike,
    which is exactly the coarseness this fixes. Verbs outside HEARTBEAT_VERBS
    (mode/scene/light_on/resume/…) are refused even when listed."""
    wanted = {str(entry).strip() for entry in configured or () if str(entry).strip()}
    trusted = [t for t in tools if t.id in wanted
               and t.id.split(":", 1)[0] in HEARTBEAT_VERBS]
    refused = []
    for entry in sorted(wanted):
        verb, sep, _entity = entry.partition(":")
        if not sep or verb not in HEARTBEAT_VERBS:
            refused.append(entry)
    return trusted, refused


def catalog_fresh(cat: Catalog | None, now: float, max_age_s: float) -> bool:
    """May she act on this catalog unprompted? Only if it is at most ``max_age_s``
    old (a minute of clock skew either way is tolerated; a catalog timestamped
    far in the future is as untrustworthy as a stale one)."""
    if cat is None:
        return False
    age = now - cat.ts
    return -60.0 <= age <= max_age_s


HEARTBEAT_RULES = """You are {name}, a home AI, checking in on the house by yourself. Nobody asked you anything.
Look at the time, the house, who is home, what your sensors report, your open loops and your checklist. Most of
the time the right answer is "nothing". Choose "say" only for something a person in the house would want to hear
now (one short, friendly sentence, under 25 words, in your own voice). Never invent readings, events or open
loops that aren't listed. Don't repeat anything you already said or did today.{actions}"""


@dataclass
class HeartbeatState:
    last: float = 0.0
    day: str = ""
    count: int = 0
    said_today: list[str] = field(default_factory=list)
    acted_today: list[str] = field(default_factory=list)


def in_hours(spec: str, local: datetime) -> bool:
    """"08:00-22:00" -> True between those times (a span past midnight works too)."""
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*", spec or "")
    if not m:
        return True
    start = int(m.group(1)) * 60 + int(m.group(2))
    end = int(m.group(3)) * 60 + int(m.group(4))
    now = local.hour * 60 + local.minute
    return start <= now < end if start <= end else (now >= start or now < end)


def _normalised(text: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", "", text.lower()).strip()


# ── "why did you do that?" — answered from the actions log ───────────────

_WHY = re.compile(
    r"^\s*(?:hey[, ]+|cortana[, ]+)?(?:"
    r"why did you (?:do|say|pause|turn|switch|dim|run|mention|announce|tell|start|stop)\b.*"
    r"|why (?:did|have) you done (?:that|this)\b.*"
    r"|what (?:have|did) you (?:done|do)(?: today| earlier| just now)?\s*\??"
    r"|what did you just do\s*\??"
    r")\s*$",
    re.IGNORECASE,
)


def wants_why(text: str) -> bool:
    """A question about her own recent actions, answerable from the actions log
    by rules — no model call, and no invented reason."""
    return bool(_WHY.match(text.strip()))


def explain_actions(work, person: str, *, owner: str, tz: ZoneInfo, now: float,
                    today_only: bool = False) -> str | None:
    """The plain-words note for the prompt, from the actions log, or None when the
    log has nothing this person may see. The owner sees every action; anyone else
    only actions that were for them."""
    if work is None:
        return None
    since = None
    if today_only:
        local = datetime.fromtimestamp(now, tz)
        since = local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    try:
        rows = work.recent_actions(person=person, owner=owner, limit=5, since=since)
    except Exception:  # the log must never cost the reply
        logger.exception("actions log read failed")
        return None
    if not rows:
        return ("Your actions log has nothing in it"
                + (" for today" if today_only else "")
                + " that you can point to. Say plainly that you have no record of doing "
                  "anything, and don't invent a reason.")
    lines = []
    for row in rows:
        when = datetime.fromtimestamp(row.ts, tz).strftime("%-I:%M %p")
        who = {"heartbeat": "on your own heartbeat check",
               "decide": "deciding from what was said",
               "rule": "asked directly", "task": "running a task",
               "tool": "using a tool", "job": "in a background job",
               "watcher": "watching a download", "clock": "a timer ringing",
               }.get(row.actor, f"via {row.actor}")
        line = f"- {when}, {who}: {row.result or row.task}"
        if row.why:
            line += f" Your recorded reason: {row.why}."
        if row.intent and row.actor in ("decide", "rule", "task"):
            line += f" (Prompted by: \"{row.intent}\")"
        lines.append(line)
    return ("From your actions log (newest first) — answer from this record only, in your "
            "own words, and don't add reasons that aren't here:\n" + "\n".join(lines))


class Agency:
    def __init__(self, settings, brain, bus=None, checklist_path: Path | None = None, work=None):
        self.settings = settings
        self.brain = brain
        self.bus = bus
        self.checklist_path = checklist_path
        self._work = work  # sc.workspace.WorkStore; else read lazily from brain.work
        self.tz = ZoneInfo(settings.timezone)
        self.hb = HeartbeatState()
        self._warned: set[str] = set()

    # ── plumbing ──────────────────────────────────────────────────────────
    @property
    def work(self):
        # sc.core builds the workspace after the agency; brain.work is the live one.
        return self._work if self._work is not None else getattr(self.brain, "work", None)

    @property
    def owner(self) -> str:
        return (getattr(self.settings, "heartbeat_owner", "") or
                getattr(self.settings, "mind_owner", "jack") or "jack").lower()

    @property
    def say_hours(self) -> str:
        return getattr(self.settings, "heartbeat_say_hours", "") or self.settings.speak_active_hours

    @property
    def act_hours(self) -> str:
        return getattr(self.settings, "heartbeat_act_hours", "") or self.settings.heartbeat_active_hours

    def _warn_once(self, key: str, message: str, *args) -> None:
        if key not in self._warned:
            self._warned.add(key)
            logger.warning(message, *args)

    def _log_action(self, **fields) -> None:
        _selfmodel_log(self.work, settings=self.settings, **fields)

    # ── decide (inside a live turn) ───────────────────────────────────────
    def wants_decision(self, text: str) -> bool:
        return bool(IMPLIED.search(text))

    async def decide(self, text: str, speaker: str, wait: float) -> str | None:
        """One model call, one tool or nothing. Returns the house note, or None if she chose nothing."""
        home = self.brain.home
        if home is None:
            return None
        tools = build_tools(home.catalog, self.settings)
        if not tools:
            return None
        turn = Turn(kind="background", user="decide")
        extra = {"response_format": {"type": "json_schema",
                                     "json_schema": {"name": "decide", "schema": decide_schema(tools)}}}
        # Presence helps decide ("I'm off to bed" with nobody else home), but
        # it is household data: only for owner/household speakers.
        role = self.brain.tasks.role(speaker) if getattr(self.brain, "tasks", None) else "anyone"
        house = home.describe(include_occupancy=role in ("owner", "household"))
        if role in ("owner", "household"):
            house = "\n".join(x for x in (house, home.presence_line(
                debounce_s=getattr(self.settings, "presence_debounce_s", 120.0),
                stale_s=getattr(self.settings, "presence_stale_s", 300.0))) if x)
        try:
            raw = await self._complete(turn, decide_prompt(text, speaker, tools, house), 60, extra,
                                       timeout=self.settings.decide_timeout_s)
        except (TurnRejected, TurnPreempted, LLMError, TimeoutError) as exc:
            logger.info("decide gave up: %s", exc)
            return None
        tool, why = parse_choice(raw, tools)
        logger.info("decide: %r -> %s (%s)", text[:80], tool.id if tool else "nothing", why)
        if tool is None:
            return None
        note = await home.run(tool.command, speaker, wait)
        self._log_action(actor="decide", person=speaker.lower(), intent=text[:300],
                         task=tool.id, entity=tool.command.entity,
                         result=f"You decided to {tool.command.what}. {note}", why=why)
        return f"You decided to {tool.command.what} ({why or 'it fit what they said'}). {note}"

    async def _complete(self, turn, messages, max_tokens, extra, *, timeout: float) -> str:
        try:
            return await asyncio.wait_for(self.brain.engine.complete(turn, messages, max_tokens=max_tokens,
                                                                     temperature=0.0, extra=extra), timeout)
        except asyncio.TimeoutError as exc:
            raise TimeoutError(str(exc)) from exc

    # ── heartbeat state: persisted, so restarts don't reset cap/dedupe ────
    def _load_state(self, now: float) -> HeartbeatState:
        """Refresh from SQLite (another instance may have written it), rolling the
        day over. Without a workspace (work = false) the RAM state is all there is,
        and a restart resets the cap — said loudly once, not silently."""
        local_day = datetime.fromtimestamp(now, self.tz).strftime("%Y-%m-%d")
        work = self.work
        if work is not None:
            try:
                record = work.heartbeat_state()
                self.hb = HeartbeatState(last=record.last_ts, day=record.day, count=record.count,
                                         said_today=list(record.said), acted_today=list(record.acted))
            except Exception:
                logger.exception("heartbeat state read failed; keeping RAM state")
        else:
            self._warn_once("no-work", "heartbeat state is RAM-only (work is off): a restart "
                                       "resets the daily cap and the don't-repeat list")
        if self.hb.day != local_day:
            self.hb.day, self.hb.count = local_day, 0
            self.hb.said_today, self.hb.acted_today = [], []
            self._save_state()
        return self.hb

    def _save_state(self) -> None:
        work = self.work
        if work is None:
            return
        try:
            work.save_heartbeat_state(day=self.hb.day, count=self.hb.count,
                                      said=self.hb.said_today[-12:], acted=self.hb.acted_today[-12:],
                                      last_ts=self.hb.last)
        except Exception:
            logger.exception("heartbeat state write failed")

    # ── heartbeat (no one asked) ──────────────────────────────────────────
    def _checklist(self) -> str:
        if self.checklist_path is None:
            return ""
        try:
            return Path(self.checklist_path).read_text(encoding="utf-8").strip()[:2000]
        except OSError:
            return ""

    def heartbeat_due(self, now: float) -> bool:
        s = self.settings
        if not s.heartbeat:
            return False
        self._load_state(now)
        if now - self.hb.last < s.heartbeat_interval_s:
            return False
        if self.hb.count >= s.heartbeat_max_per_day:
            return False
        local = datetime.fromtimestamp(now, self.tz)
        # The tick window is the union of the say and act windows (and the legacy
        # active hours), so extending act hours to 23:30 for a late-night pause
        # ticks then too, while speech still stops at the say-hours end.
        return any(in_hours(spec, local) for spec in
                   (s.heartbeat_active_hours, self.say_hours, self.act_hours))

    async def heartbeat_if_due(self, now: float | None = None) -> str:
        now = time.time() if now is None else now
        if not self.heartbeat_due(now):
            return "not due"
        self.hb.last = now
        self._save_state()
        return await self.heartbeat(now)

    def _open_loops_text(self, now: float) -> str:
        work = self.work
        if work is None:
            return ""
        try:
            loops = work.open_loops(now=now)
        except Exception:
            logger.exception("open loops read failed")
            return ""
        lines: list[str] = []
        for timer in loops.get("timers", []):
            due = datetime.fromtimestamp(timer["due"], self.tz).strftime("%A %-I:%M %p")
            overdue = " (overdue)" if timer["due"] <= now else ""
            lines.append(f"- Timer for {timer['owner'].capitalize()}: {timer['label']}, due {due}{overdue}.")
        for download in loops.get("downloads", []):
            title = download["title"] + (f" ({download['year']})" if download.get("year") else "")
            if download.get("finished"):
                when = datetime.fromtimestamp(download["finished"], self.tz).strftime("%A %-I:%M %p")
                lines.append(f"- Download finished {when} for {download['owner'].capitalize()}: "
                             f"{title} is {download['state']} (already announced once when it finished).")
            else:
                pct = int(round(100 * float(download.get("progress") or 0)))
                lines.append(f"- Download running for {download['owner'].capitalize()}: {title}, "
                             f"{download['state']}, {pct}% there.")
        for confirm in loops.get("confirms", []):
            lines.append(f"- Waiting on a confirmation from {confirm['person'].capitalize()}: "
                         f"{confirm['prompt']}")
        for promise in loops.get("promises", []):
            due = (f", due {datetime.fromtimestamp(promise['due'], self.tz).strftime('%A %-I:%M %p')}"
                   if promise.get("due") else "")
            overdue = " (overdue)" if promise.get("due") and promise["due"] <= now else ""
            lines.append(f"- Follow-up promised to {promise['person'].capitalize()}: "
                         f"{promise['text']}{due}{overdue}.")
        for research in loops.get("research", []):
            if research["status"] == "queued":
                lines.append(f"- Research still running for {research['owner'].capitalize()}: "
                             f"{research['task']}.")
            else:
                lines.append(f"- Research finished for {research['owner'].capitalize()}: "
                             f"{research['task']} — {research['result']} (already sent as a notice).")
        if not lines:
            return ""
        return "Your open loops (things you started or were asked to watch):\n" + "\n".join(lines[:10])

    @staticmethod
    def _sensors_text(cat: Catalog | None) -> str:
        """Catalog items that are facts, not controls (bins, fire danger, …), so the
        checklist can act on them. Only what KEEP publishes; never invented."""
        if cat is None:
            return ""
        lines = []
        for item in cat.items:
            if item.domain in ("script", "media_player", "light", "person", "input_select"):
                continue
            if item.domain == "binary_sensor" and (item.device_class == "occupancy"
                                                   or "occupancy" in item.id):
                continue  # occupancy has its own line; don't say it twice
            state = " ".join(str(item.state or "").split())
            if state and state.lower() not in ("unknown", "unavailable"):
                lines.append(f"- {item.name}: {state}" + (f" ({item.title})" if item.title else ""))
        if not lines:
            return ""
        return "House sensors KEEP publishes:\n" + "\n".join(lines[:8])

    async def heartbeat(self, now: float) -> str:
        s = self.settings
        self._load_state(now)
        if self.hb.count >= s.heartbeat_max_per_day:
            return "not due"
        home = self.brain.home
        cat = getattr(home, "last_catalog", None) if home is not None else None
        if cat is None and home is not None:
            cat = home.catalog
        local = datetime.fromtimestamp(now, self.tz)
        max_age = float(getattr(s, "heartbeat_catalog_max_age_s", 300.0))
        fresh = catalog_fresh(cat, now, max_age)
        can_act = fresh and in_hours(self.act_hours, local)
        tools: list[Tool] = []
        if can_act:
            tools, refused = trusted_tools(build_tools(cat, self.settings), s.heartbeat_actions)
            # One exact action per tool id, and never the same trusted action twice in a day.
            tools = [t for t in tools if t.id not in self.hb.acted_today]
            for entry in refused:
                self._warn_once(f"trust:{entry}",
                                "heartbeat_actions entry %r trusts nothing: list exact tool ids "
                                "like 'pause:media_player.mami_minutes_tv' (quietening/stopping "
                                "verbs only); a bare entity id no longer grants every action on it",
                                entry)
        elif s.heartbeat_actions and not fresh:
            logger.info("heartbeat: catalog is %s, so no trusted action this tick",
                        "missing" if cat is None else f"{int(now - cat.ts)}s old")
        context = [f"Local time: {local.strftime('%A %-d %B %Y, %-I:%M %p')}."]
        if home is not None and home.describe():
            context.append(home.describe())
        elif cat is not None and cat.mode:
            context.append(f"House Mode: {cat.mode}.")
        if cat is not None:
            # Presence + occupancy (Phase 6), same wording as a turn's
            # "Right now": unknown is not nobody, stale is last-known. The
            # heartbeat speaks to the household, so household data belongs
            # here; the notice it produces is owner-tagged (below).
            context.append(render_presence(
                cat, now,
                debounce_s=float(getattr(s, "presence_debounce_s", 120.0)),
                stale_s=float(getattr(s, "presence_stale_s", 300.0))))
            occupancy = render_occupancy(
                cat, now, stale_s=float(getattr(s, "presence_stale_s", 300.0)))
            if occupancy:
                context.append(occupancy)
            if not fresh:
                context.append("The house catalog is stale, so you may not act on it this check; "
                               "mentioning an open loop is still fine.")
        sensors = self._sensors_text(cat)
        if sensors:
            context.append(sensors)
        # Change-only senses (Phase 6): full detail on a fresh detection,
        # one quiet line otherwise, tracked for the heartbeat audience so it
        # neither repeats itself nor spends a conversation's detail.
        senses_obj = getattr(self.brain, "senses", None)
        senses = senses_obj.describe(audience="heartbeat") if senses_obj is not None else None
        if senses:
            context.append(senses)
        loops = self._open_loops_text(now)
        if loops:
            context.append(loops)
        if self.hb.said_today:
            context.append("You already said or did today (do not repeat these):\n"
                           + "\n".join(f"- {x}" for x in self.hb.said_today))
        checklist = self._checklist()
        if checklist:
            context.append("Your checklist:\n" + checklist)
        actions = ""
        if tools:
            actions = ("\nYou may also run one of the listed actions by yourself, only when the checklist calls for "
                       "it:\n" + "\n".join(f"- {t.id}: {t.label}" for t in tools))
        schema = decide_schema(tools, extra_choices=("say",))
        schema["properties"]["message"] = {"type": "string", "maxLength": 200}
        schema["required"] = ["choice", "why", "message"]
        messages = [{"role": "system", "content": HEARTBEAT_RULES.format(name=s.assistant_name, actions=actions)},
                    {"role": "user", "content": "\n\n".join(context)}]
        turn = Turn(kind="background", user="heartbeat")
        extra = {"response_format": {"type": "json_schema", "json_schema": {"name": "heartbeat", "schema": schema}}}
        try:
            raw = await self._complete(turn, messages, 120, extra, timeout=s.background_total_s)
            data = json.loads(raw)
        except (TurnRejected, TurnPreempted, LLMError, TimeoutError, ValueError, TypeError) as exc:
            logger.info("heartbeat gave up: %s", exc)
            return "failed"
        choice = str(data.get("choice", "nothing"))
        why = " ".join(str(data.get("why", "")).split())[:80]
        message = " ".join(str(data.get("message", "")).split())[:200]
        if choice == "say" and message:
            if _normalised(message) in {_normalised(x) for x in self.hb.said_today}:
                logger.info("heartbeat dedupe: already said %r today", message)
                return "nothing"
            self.hb.count += 1
            self.hb.said_today = [*self.hb.said_today, message][-12:]
            self._save_state()
            fields = self._speak_fields(message, now, cat)
            self._notice(message, now, **fields)
            self._log_action(actor="heartbeat", person=self.owner, intent="heartbeat check",
                             task="say", entity=fields.get("room", ""),
                             result=(f"Said unprompted: \"{message}\" "
                                     f"({'spoken in the ' + fields['room'] if fields.get('speak') else 'notification only'})."),
                             why=why, now=now)
            logger.info("heartbeat said: %s", message)
            return "said"
        tool = next((t for t in tools if t.id == choice), None)
        if tool is not None and home is not None:
            # Re-check freshness at the moment of acting: the catalog may have aged
            # past the limit while the model was thinking.
            cat_now = getattr(home, "last_catalog", None) or cat
            if not catalog_fresh(cat_now, time.time() if abs(time.time() - now) < 60 else now, max_age):
                self._log_action(actor="heartbeat", person=self.owner, intent="heartbeat check",
                                 task=tool.id, entity=tool.command.entity,
                                 result=f"Refused to {tool.command.what}: the house catalog was "
                                        "stale, so nothing was done.", why=why, now=now)
                logger.info("heartbeat refused %s: stale catalog", tool.id)
                return "refused"
            self.hb.count += 1
            self.hb.acted_today = [*self.hb.acted_today, tool.id][-12:]
            self.hb.said_today = [*self.hb.said_today, f"(did) {tool.command.what}"][-12:]
            self._save_state()
            note = await home.run(tool.command, "cortana", s.home_wait_chat_s)
            text = message or f"I {tool.command.what}."
            room, _why = self._route_room(cat_now, now)
            # A trusted action is quiet by design (pausing the TV at 10:30 PM and then
            # announcing it would defeat the point): notification only, explained in
            # the actions log and answerable via "why did you do that?".
            self._notice(text, now, kind="heartbeat_action", owner=self.owner,
                         priority="normal", room=room, speak=False,
                         speak_reason="trusted heartbeat actions are quiet; notification only",
                         action=tool.id, result=note)
            self._log_action(actor="heartbeat", person=self.owner, intent="heartbeat check",
                             task=tool.id, entity=tool.command.entity,
                             result=f"Acted unprompted: {tool.command.what}. {note}",
                             why=why, now=now)
            logger.info("heartbeat did %s: %s", tool.id, note)
            return "acted"
        return "nothing"

    def _route_room(self, cat: Catalog | None, now: float) -> tuple[str, str]:
        """(room, why) for a heartbeat notice (Phase 6): an occupied room
        when fresh occupancy is known, else the heartbeat/default room. A
        stale catalog routes nowhere special — occupancy from an hour ago
        is not where anyone is now."""
        from sc.speak import choose_room

        preferred = (getattr(self.settings, "heartbeat_room", "") or
                     getattr(getattr(self.brain, "speaker", None), "default_room", "lounge"))
        stale_s = float(getattr(self.settings, "presence_stale_s", 300.0))
        if cat is None or now - cat.ts > stale_s:
            return choose_room(preferred, ())
        return choose_room(preferred, cat.occupied_rooms)

    def _speak_fields(self, message: str, now: float, cat: Catalog | None = None) -> dict:
        """Notice fields for a proactive heartbeat message (sc/speak.py guardrails):
        the Home Assistant automation speaks it only when the say hours, daily
        cap and presence allow, in an occupied room when occupancy is known
        (else the heartbeat/default room); otherwise it is a notification
        only. Without the speak script in KEEP's catalog it never speaks.
        Presence from a stale catalog is unknown, not last-known: unknown
        allows (Phase 1 behaviour), stale-away must not mute her forever if
        Home Assistant dies, and stale occupancy must not route speech."""
        speaker = getattr(self.brain, "speaker", None)
        home = getattr(self.brain, "home", None)
        catalog = cat if cat is not None else (home.last_catalog if home is not None else None)
        room, room_why = self._route_room(catalog, now)
        if speaker is None or catalog is None:
            return {"kind": "heartbeat", "owner": self.owner, "priority": "normal",
                    "room": room, "speak": False, "presence": "unknown",
                    "room_reason": room_why,
                    "speak_reason": "speaking isn't set up"}
        from sc.speak import SCRIPT as SPEAK_SCRIPT

        stale_s = float(getattr(self.settings, "presence_stale_s", 300.0))
        fresh = now - catalog.ts <= stale_s
        presence = catalog.anyone_home if fresh else None
        request, refused = speaker.proactive_decision(
            message, now=now, presence=presence, room=room)
        local = datetime.fromtimestamp(now, self.tz)
        if not in_hours(self.say_hours, local):
            refused = refused or (f"outside heartbeat say hours ({self.say_hours}); "
                                  "notification only")
        if not any(i.id == SPEAK_SCRIPT for i in catalog.of("script")):
            refused = refused or "speaking isn't set up in Home Assistant yet"
        if not refused:
            speaker.record_notice(request, now=now)
        fields = speaker.notice_fields(request, speak=not refused, reason=refused)
        fields["kind"] = "heartbeat"
        fields["owner"] = self.owner
        # Derived presence on the notice is a summary for the household's own
        # automation (owner-tagged above), never names or last-seen detail.
        fields["presence"] = ("home" if presence is True else
                              "away" if presence is False else "unknown")
        fields["room_reason"] = room_why
        return fields

    def _notice(self, message: str, now: float, **more) -> None:
        if self.bus is None:
            return
        payload = json.dumps({"text": message, "ts": now, "by": "cortana", **more})
        self.bus.publish(NOTICE_TOPIC, payload, retain=False)
