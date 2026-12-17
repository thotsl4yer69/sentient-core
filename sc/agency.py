"""Cortana deciding for herself, inside the fence KEEP already draws.

Two things, both with the one loaded model and grammar-constrained JSON:

* **decide**: when a message implies a house action the rule parsers didn't catch ("it's way too
  dark in here", "I'm off to bed", "the TV is too loud"), the model picks ONE tool from a list
  built from KEEP's catalog, or "nothing". The choice still goes through HomeControl.run, so KEEP's
  automation remains the allowlist and Home Assistant confirms or refuses it. One step, no loops.
* **heartbeat**: every ``heartbeat_interval_s`` inside active hours, while nobody is talking, she
  looks at the time, the house and what the senses report, plus her checklist
  (personality/heartbeat.md), and either stays quiet or says one short thing. The notice goes out
  on MQTT (``sc/cortana/notice``) for a Home Assistant automation to show or speak. She acts on her
  own only for tools listed in ``heartbeat_actions`` (empty by default). No private memories or
  facts go into the heartbeat, because nobody in particular is in the room.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from sc.home import NOT_SCENES, Catalog, Command
from sc.llm import LLMError
from sc.turns import Turn, TurnPreempted, TurnRejected

logger = logging.getLogger("sc.agency")

NOTICE_TOPIC = "sc/cortana/notice"
MAX_TOOLS = 48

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


HEARTBEAT_RULES = """You are {name}, a home AI, checking in on the house by yourself. Nobody asked you anything.
Look at the time, the house and what your sensors report, and your checklist. Most of the time the right
answer is "nothing". Choose "say" only for something a person in the house would want to hear now (one short,
friendly sentence, under 25 words, in your own voice). Never invent readings or events that aren't listed.
Don't repeat anything you already said today.{actions}"""


@dataclass
class HeartbeatState:
    last: float = 0.0
    day: str = ""
    count: int = 0
    said_today: list[str] | None = None


def in_hours(spec: str, local: datetime) -> bool:
    """"08:00-22:00" -> True between those times (a span past midnight works too)."""
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*", spec or "")
    if not m:
        return True
    start = int(m.group(1)) * 60 + int(m.group(2))
    end = int(m.group(3)) * 60 + int(m.group(4))
    now = local.hour * 60 + local.minute
    return start <= now < end if start <= end else (now >= start or now < end)


class Agency:
    def __init__(self, settings, brain, bus=None, checklist_path: Path | None = None):
        self.settings = settings
        self.brain = brain
        self.bus = bus
        self.checklist_path = checklist_path
        self.tz = ZoneInfo(settings.timezone)
        self.hb = HeartbeatState(said_today=[])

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
        try:
            raw = await self._complete(turn, decide_prompt(text, speaker, tools, home.describe()), 60, extra,
                                       timeout=self.settings.decide_timeout_s)
        except (TurnRejected, TurnPreempted, LLMError, TimeoutError) as exc:
            logger.info("decide gave up: %s", exc)
            return None
        tool, why = parse_choice(raw, tools)
        logger.info("decide: %r -> %s (%s)", text[:80], tool.id if tool else "nothing", why)
        if tool is None:
            return None
        note = await home.run(tool.command, speaker, wait)
        return f"You decided to {tool.command.what} ({why or 'it fit what they said'}). {note}"

    async def _complete(self, turn, messages, max_tokens, extra, *, timeout: float) -> str:
        try:
            return await asyncio.wait_for(self.brain.engine.complete(turn, messages, max_tokens=max_tokens,
                                                                     temperature=0.0, extra=extra), timeout)
        except asyncio.TimeoutError as exc:
            raise TimeoutError(str(exc)) from exc

    # ── heartbeat (no one asked) ──────────────────────────────────────────
    def _checklist(self) -> str:
        if self.checklist_path is None:
            return ""
        try:
            return Path(self.checklist_path).read_text(encoding="utf-8").strip()[:1500]
        except OSError:
            return ""

    def heartbeat_due(self, now: float) -> bool:
        s = self.settings
        if not s.heartbeat:
            return False
        local = datetime.fromtimestamp(now, self.tz)
        day = local.strftime("%Y-%m-%d")
        if day != self.hb.day:
            self.hb.day, self.hb.count, self.hb.said_today = day, 0, []
        if now - self.hb.last < s.heartbeat_interval_s:
            return False
        if self.hb.count >= s.heartbeat_max_per_day:
            return False
        return in_hours(s.heartbeat_active_hours, local)

    async def heartbeat_if_due(self, now: float | None = None) -> str:
        now = time.time() if now is None else now
        if not self.heartbeat_due(now):
            return "not due"
        self.hb.last = now
        return await self.heartbeat(now)

    async def heartbeat(self, now: float) -> str:
        s = self.settings
        home = self.brain.home
        tools = [t for t in build_tools(home.catalog if home else None, self.settings)
                 if t.command.entity in s.heartbeat_actions or t.id in s.heartbeat_actions]
        local = datetime.fromtimestamp(now, self.tz)
        context = [f"Local time: {local.strftime('%A %-d %B %Y, %-I:%M %p')}."]
        if home is not None and home.describe():
            context.append(home.describe())
        senses = self.brain.senses.describe() if self.brain.senses is not None else None
        if senses:
            context.append(senses)
        if self.hb.said_today:
            context.append("You already said today:\n" + "\n".join(f"- {x}" for x in self.hb.said_today))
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
        message = " ".join(str(data.get("message", "")).split())[:200]
        if choice == "say" and message:
            self.hb.count += 1
            self.hb.said_today = [*(self.hb.said_today or []), message][-6:]
            self._notice(message, now, **self._speak_fields(message, now))
            logger.info("heartbeat said: %s", message)
            return "said"
        tool = next((t for t in tools if t.id == choice), None)
        if tool is not None and home is not None:
            self.hb.count += 1
            note = await home.run(tool.command, "cortana", s.home_wait_chat_s)
            self.hb.said_today = [*(self.hb.said_today or []), f"(did) {tool.command.what}"][-6:]
            self._notice(message or f"I {tool.command.what}.", now, kind="heartbeat_action",
                         priority="normal", speak=False, action=tool.id, result=note)
            logger.info("heartbeat did %s: %s", tool.id, note)
            return "acted"
        return "nothing"

    def _speak_fields(self, message: str, now: float) -> dict:
        """Notice fields for a proactive heartbeat message (sc/speak.py guardrails):
        the Home Assistant automation speaks it in the default room only when the
        hours, daily cap and presence allow; otherwise it is a notification only.
        Without the speak script in KEEP's catalog it never speaks."""
        speaker = getattr(self.brain, "speaker", None)
        home = getattr(self.brain, "home", None)
        catalog = home.catalog if home is not None else None
        if speaker is None or catalog is None:
            return {"kind": "heartbeat", "priority": "normal", "speak": False,
                    "speak_reason": "speaking isn't set up"}
        from sc.speak import SCRIPT as SPEAK_SCRIPT

        request, refused = speaker.proactive_decision(message, now=now, presence=catalog.anyone_home)
        if not any(i.id == SPEAK_SCRIPT for i in catalog.of("script")):
            refused = refused or "speaking isn't set up in Home Assistant yet"
        if not refused:
            speaker.record_notice(request, now=now)
        fields = speaker.notice_fields(request, speak=not refused, reason=refused)
        fields["kind"] = "heartbeat"
        return fields

    def _notice(self, message: str, now: float, **more) -> None:
        if self.bus is None:
            return
        payload = json.dumps({"text": message, "ts": now, "by": "cortana", **more})
        self.bus.publish(NOTICE_TOPIC, payload, retain=False)
