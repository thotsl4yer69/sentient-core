"""Cortana controls the house: KEEP's own entities, through Home Assistant, over MQTT.

Home Assistant publishes the catalog (retained, ``sc/home/catalog``): what KEEP lets Cortana
control, with names, areas and states. A request that names one of them becomes a command on
``sc/home/cmd``; KEEP's "Cortana commands" automation checks the entity against the same rule
and the action against a per-domain list, runs it, and answers on ``sc/home/result``. Cortana
is told what Home Assistant actually said, so she never claims a change that didn't happen.

Commands are found by rules, not by the model: small models are unreliable at tool calls, and a
missed command is better than a wrong one. Questions ("is the TV on?") are never commands; the
catalog's states go into the prompt so she can answer them.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time
import uuid
from dataclasses import dataclass, field

from sc.bus import Bus

log = logging.getLogger("sc.home")

CATALOG = "sc/home/catalog"
COMMAND = "sc/home/cmd"
RESULT = "sc/home/result"
REFRESH = "sc/home/refresh"
# KEEP scripts that are tools, not scenes someone runs by name.
NOT_SCENES = ("script.keep_play_movie", "script.keep_find_radio_sensors", "script.keep_cortana_media",
              "script.keep_cortana_speak",
              # Phase 3 task scripts (sc/tasks.py): tools with fields, not scenes by name.
              "script.keep_shopping_add", "script.keep_tapline_routine")
STALE_S = 900.0  # a catalog older than this is not trusted (Home Assistant republishes every minute)

_SYNONYMS = [(r"\b(telly|television)\b", "tv"), (r"\blamps?\b", "light"), (r"\bspeakers\b", "speaker"),
             (r"\bgood night\b", "goodnight"), (r"\bturn it\b", "turn"), (r"\b(the|my|our)\b", " ")]
_POLITE = re.compile(r"^(?:(?:hey|ok|okay|yo)\s+)?(?:cortana\s+)?(?:(?:can|could|would|will) you\s+|please\s+)*")
_QUESTION = re.compile(r"^(?:is|are|was|were|what|whats|which|who|whos|why|how|when|where|does|did|has|have)\b")
_CONTROL = re.compile(r"\b(?:turn|switch|power)\s+(?:on|off|up|down)\b|\b(?:on|off)\s*$|\b(?:pause|resume|unpause|"
                      r"mute|unmute|volume|louder|quieter|skip|dim|brighten|lights?)\b")


def norm(text: str) -> str:
    t = text.lower().replace("&", " and ").replace("’", "'")
    t = re.sub(r"'", "", t)
    t = re.sub(r"[^a-z0-9% ]+", " ", t)
    for pat, rep in _SYNONYMS:
        t = re.sub(pat, rep, t)
    t = re.sub(r"\bcortana\b", " ", t)
    t = re.sub(r"\bplease\b", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def _has(text: str, phrase: str) -> bool:
    return bool(phrase) and re.search(rf"(?:^| ){re.escape(phrase)}(?: |$)", text) is not None


@dataclass
class Item:
    id: str
    name: str
    domain: str
    area: str = ""
    state: str = ""
    title: str = ""
    aliases: list[str] = field(default_factory=list)

    @property
    def kind(self) -> str:
        n = norm(self.name)
        if self.domain == "light":
            return "light"
        if self.domain == "script":
            return "scene"
        if "kodi" in n:
            return "kodi"
        if re.search(r"\btv\b", n):
            return "tv"
        return "speaker"


@dataclass
class Catalog:
    items: list[Item]
    modes: list[str]
    mode: str
    ts: float
    # Who is home, when KEEP publishes it (Phase 6): person name -> "home"/"not_home".
    # Empty means presence isn't published yet, which is not the same as nobody home.
    presence: dict[str, str] = field(default_factory=dict)

    @property
    def anyone_home(self) -> bool | None:
        """True/False when presence is known, None when KEEP doesn't publish it yet."""
        if not self.presence:
            return None
        return any(state == "home" for state in self.presence.values())

    @classmethod
    def parse(cls, payload: bytes | str) -> Catalog:
        data = json.loads(payload)
        items = []
        for raw in data.get("items", []):
            if not isinstance(raw, dict) or "." not in str(raw.get("id", "")):
                continue
            item = Item(id=str(raw["id"]), name=str(raw.get("name") or raw["id"]),
                        domain=str(raw["id"]).split(".", 1)[0], area=str(raw.get("area") or ""),
                        state=str(raw.get("state") or ""), title=str(raw.get("title") or ""))
            item.aliases = _aliases(item)
            items.append(item)
        presence: dict[str, str] = {}
        raw_presence = data.get("presence")
        if isinstance(raw_presence, dict):
            presence = {str(k): str(v) for k, v in raw_presence.items()}
        for item in items:  # person.* items in the catalog count too
            if item.domain == "person" and item.state:
                presence.setdefault(item.id.split(".", 1)[1], item.state)
        return cls(items=items, modes=[str(m) for m in data.get("modes", [])], mode=str(data.get("mode") or ""),
                   ts=float(data.get("ts") or time.time()), presence=presence)

    def of(self, *domains: str) -> list[Item]:
        return [i for i in self.items if i.domain in domains]


def _aliases(item: Item) -> list[str]:
    n = norm(re.sub(r"^\s*KEEP\s*:\s*", "", item.name, flags=re.IGNORECASE))
    words = n.split()
    while len(words) > 1 and words[-1] == words[-2]:  # "mami minutes tv tv"
        words.pop()
    out = [" ".join(words)]
    area = norm(item.area)
    kind = item.kind
    if item.domain == "media_player":
        out.append(kind)  # "tv", "kodi", "speaker": used only when it picks out one device
        if area:
            out.append(f"{area} {kind}")
    if item.domain == "light":
        base = re.sub(r"\s*\blights?$", "", " ".join(words)).strip()
        out += [f"{base} light", f"{base} lights"] if base else []
        if area:
            out += [f"{area} light", f"{area} lights"]
    return [a for i, a in enumerate(out) if a and a not in out[:i]]


@dataclass
class Command:
    action: str            # e.g. "script.turn_on", "media_player.media_pause"
    entity: str
    what: str              # how Cortana describes it: "Movie mode", "pause the Lounge TV"
    data: dict = field(default_factory=dict)
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])

    def payload(self, speaker: str) -> str:
        return json.dumps({"id": self.id, "action": self.action, "entity_id": self.entity, "data": self.data,
                           "by": "cortana", "speaker": speaker})


@dataclass
class Miss:
    note: str


def _find(text: str, items: list[Item]) -> list[Item]:
    """Items named in the text, preferring the longest matching alias; a generic alias ("tv")
    only counts when it names exactly one item."""
    best: dict[str, int] = {}
    for item in items:
        for a in item.aliases:
            if _has(text, a):
                best[item.id] = max(best.get(item.id, 0), len(a))
    if not best:
        return []
    top = max(best.values())
    hits = [i for i in items if best.get(i.id) == top]
    return hits if len(hits) == 1 else []


_MEDIA_VERBS = [
    (r"\b(?:turn|switch|power) off\b|\boff$", "turn_off", "turn off"),
    (r"\b(?:turn|switch|power) on\b|\bon$", "turn_on", "turn on"),
    (r"\bunmute\b", "volume_mute:false", "unmute"),
    (r"\bmute\b", "volume_mute:true", "mute"),
    (r"\bpause\b", "media_pause", "pause"),
    (r"\b(?:resume|unpause|continue)\b|^play$|^play (?:it|again)\b", "media_play", "resume"),
    (r"\bstop\b", "media_stop", "stop"),
    (r"\b(?:volume up|turn up|louder)\b", "volume_up", "turn up"),
    (r"\b(?:volume down|turn down|quieter|softer)\b", "volume_down", "turn down"),
    (r"\b(?:skip|next)\b", "media_next_track", "skip to the next track on"),
    (r"\b(?:previous|go back)\b", "media_previous_track", "go back a track on"),
    (r"^play\b", "media_play!", "resume"),  # "play the TV": only with a device named
]


def parse(text: str, cat: Catalog | None) -> Command | Miss | None:
    t = norm(_POLITE.sub("", text.strip().lower()))
    t = norm(_POLITE.sub("", t))
    if not t or cat is None:
        return None
    words = t.split()

    # Movies through KEEP's own movie script (title search, Kodi or the TV).
    movie_script = next((i for i in cat.of("script") if i.id == "script.keep_play_movie"), None)
    if movie_script and re.search(r"\b(?:suggest|recommend)\b.*\b(?:movie|film)s?\b|\bwhat (?:movie|film) should\b", t):
        return Command("script.keep_play_movie", movie_script.id, "suggest a film", {"action": "suggest"})
    if _QUESTION.match(t):
        return None

    # Scenes: KEEP's scripts by name ("movie mode", "goodnight", "im home").
    scenes = [i for i in cat.of("script") if i.id not in NOT_SCENES]
    for item in sorted(scenes, key=lambda i: -len(i.aliases[0])):
        name = item.aliases[0]
        if _has(t, name) and (len(words) <= len(name.split()) + 3
                              or re.search(r"\b(?:run|start|activate|do|set|switch to|turn on|put on)\b", t)):
            return Command("script.turn_on", item.id, re.sub(r"^KEEP:\s*", "", item.name))

    # House mode (Home / Away / Night).
    if cat.modes:
        opts = {norm(m): m for m in cat.modes}
        m = re.search(r"\b(?:house|home)(?: mode)? to (\w+)\b", t) or re.search(r"^(?:\w+ )?(\w+) mode$", t)
        if m and m.group(1) in opts:
            mode = opts[m.group(1)]
            return Command("input_select.select_option", "input_select.house_mode", f"set House Mode to {mode}",
                           {"option": mode})

    lights = cat.of("light")
    if re.search(r"\blights?\b", t):
        on = re.search(r"\bon\b|\bbrighten\b|\d+ ?%|\d+ percent", t) is not None
        off = re.search(r"\boff\b", t) is not None
        dim = re.search(r"\bdim\b", t) is not None
        if not lights:
            return Miss("KEEP has no lights connected to Home Assistant, so nothing was switched.")
        hits = _find(t, lights)
        if not hits and len(lights) == 1:
            # The only light is a safe guess for "turn the light on", never for
            # a named room it isn't in ("kitchen light" with only a lounge lamp
            # must miss, not switch the lounge).
            m = re.search(r"\b([a-z]+(?: [a-z]+)?) lights?\b", t)
            qualifier = m.group(1) if m else ""
            qualifier = re.sub(r"^(?:the|a|an|my|all) ", "", qualifier)
            light = lights[0]
            if qualifier in ("", "the", "all") or _has(f" {qualifier} ", norm(light.area)) \
                    or qualifier in norm(light.name):
                hits = lights
        if not hits:
            names = ", ".join(i.name for i in lights[:8])
            return Miss(f"No KEEP light matched that, so nothing was switched. Lights: {names}.")
        light = hits[0]
        if off:
            return Command("light.turn_off", light.id, f"turn off {light.name}")
        pct = re.search(r"(\d{1,3}) ?(?:%|percent)", t)
        if pct or dim:
            level = min(100, int(pct.group(1))) if pct else 30
            return Command("light.turn_on", light.id, f"set {light.name} to {level}%", {"brightness_pct": level})
        if on:
            return Command("light.turn_on", light.id, f"turn on {light.name}")

    media = cat.of("media_player")
    vol = re.search(r"\bvolume\b(?:.*?\b(?:to|at))? (\d{1,3})(?: ?%| percent)?\b", t)
    for pattern, action, verb in ([(r"\bvolume\b", "volume_set", "set the volume on")] if vol else []) \
            + _MEDIA_VERBS:
        if not re.search(pattern, t):
            continue
        hits = _find(t, media)
        explicit = action.endswith("!")
        action = action.rstrip("!")
        if explicit and not (hits and t[5:].strip() in hits[0].aliases):
            continue
        if not hits:
            playing = [i for i in media if i.state == "playing"]
            paused = [i for i in media if i.state == "paused"]
            pool = paused if action == "media_play" else playing
            if action not in ("turn_on", "turn_off") and len(pool) == 1:
                hits = pool
        if not hits:
            if action in ("turn_on", "turn_off") and not media:
                return None
            names = ", ".join(i.name for i in media[:8])
            return Miss(f"It wasn't clear which KEEP media player was meant, so nothing was changed. "
                        f"Media players: {names}.")
        item = hits[0]
        service, _, flag = action.partition(":")
        data: dict = {}
        if flag:
            data["is_volume_muted"] = flag == "true"
        if service == "volume_set":
            data["volume_level"] = round(min(100, int(vol.group(1))) / 100, 2)
        return Command(f"media_player.{service}", item.id, f"{verb} {item.name}", data)

    # "play Aliens", "put on the movie Heat on Kodi", "I want to watch The Matrix".
    if movie_script:
        m = re.search(r"^(?:play|put on|watch|start|i want to watch|lets watch)\s+(?:movie |film )?(.+?)"
                      r"(?:\s+on\s+(kodi|tv))?$", t)
        if m and m.group(1) and not _find(m.group(1), media) and not re.search(r"\b(?:music|songs?|radio|playlist|something|podcast)\b|^it$", m.group(1)):
            data = {"title": m.group(1), "action": "play"}
            if m.group(2):
                data["where"] = m.group(2)
            return Command("script.keep_play_movie", movie_script.id, f"play {m.group(1)}", data)

    if _CONTROL.search(t):
        return Miss("That sounded like a house command, but it didn't match anything KEEP lets Cortana "
                    "control, so nothing was changed.")
    return None


class HomeControl:
    """The catalog (kept up to date from MQTT) and the command round trip."""

    def __init__(self, bus: Bus):
        self.bus = bus
        self._catalog: Catalog | None = None
        self._waiting: dict[str, tuple[asyncio.AbstractEventLoop, asyncio.Future]] = {}
        self._lock = threading.Lock()
        bus.subscribe(CATALOG, self._on_catalog)
        bus.subscribe(RESULT, self._on_result)

    def ask_refresh(self) -> None:
        self.bus.publish(REFRESH, "1", retain=False)

    @property
    def catalog(self) -> Catalog | None:
        cat = self._catalog
        if cat is None or time.time() - cat.ts > STALE_S:
            return None
        return cat

    @property
    def last_catalog(self) -> Catalog | None:
        """The newest catalog received, however old. Callers that act unprompted
        (the heartbeat) check its age themselves against their own, stricter limit
        and refuse on stale state; everyone else should use ``catalog``."""
        return self._catalog

    def catalog_age_s(self, now: float | None = None) -> float | None:
        """Seconds since the catalog's own timestamp, or None if none arrived."""
        if self._catalog is None:
            return None
        return (time.time() if now is None else now) - self._catalog.ts

    def _on_catalog(self, topic: str, payload: bytes) -> None:
        try:
            self._catalog = Catalog.parse(payload)
        except (ValueError, TypeError) as exc:
            log.warning("bad house catalog: %s", exc)

    def _on_result(self, topic: str, payload: bytes) -> None:
        try:
            data = json.loads(payload)
        except ValueError:
            return
        with self._lock:
            waiter = self._waiting.pop(str(data.get("id")), None)
        if waiter:
            loop, fut = waiter
            loop.call_soon_threadsafe(lambda: fut.done() or fut.set_result(data))

    def describe(self, enabled_tasks: set[str] | None = None) -> str | None:
        """For the prompt: what she can control, and the house right now.

        ``enabled_tasks`` is the task registry's enabled set (sc/tasks.py):
        a disabled speak/house_scene task is not claimed here either. None
        keeps the pre-registry behaviour (claim what the catalog shows)."""
        cat = self.catalog
        if cat is None:
            return None
        scenes = [re.sub(r"^KEEP:\s*", "", i.name) for i in cat.of("script") if i.id not in NOT_SCENES]
        if enabled_tasks is not None and "house_scene" not in enabled_tasks:
            scenes = []
        can_speak = any(i.id == "script.keep_cortana_speak" for i in cat.of("script")) \
            and (enabled_tasks is None or "speak" in enabled_tasks)
        can_tasks = enabled_tasks or set()
        extra = ""
        if "shopping_add" in can_tasks and any(i.id == "script.keep_shopping_add"
                                               for i in cat.of("script")):
            extra += "; add items to the shopping list"
        if "tapline_routine" in can_tasks and any(i.id == "script.keep_tapline_routine"
                                                  for i in cat.of("script")):
            extra += "; run Tapline routines by name"
        lines = ["## The house (KEEP, through Home Assistant)",
                 "You can run these when someone asks: "
                 + (", ".join(scenes) + "; " if scenes else "")
                 + "set House Mode ("
                 + "/".join(cat.modes) + "); pause, resume, stop, mute and change the volume of the media "
                 "players; turn lights on and off; play films from the movie archive; play music on Spotify (through the "
                 "Echo speakers); open TV apps; play shows and films from Jellyfin on the TV, Kodi or the Samsung"
                 + ("; speak a message through the house speakers by room when someone asks "
                    "(\"tell the lounge dinner's ready\"; Echo rooms hear Alexa's voice)" if can_speak else "")
                 + extra
                 + ". You only change something when the latest message asks for it; "
                 "what Home Assistant actually did is under 'Just now in the house'. Never claim a change it "
                 "doesn't confirm."]
        if cat.mode:
            lines.append(f"House Mode: {cat.mode}.")
        if cat.presence:
            home_now = sorted(name for name, state in cat.presence.items() if state == "home")
            lines.append("Home now: " + (", ".join(home_now) if home_now else "nobody") + ".")
        playing = [f"{i.name} ({i.area or 'no room'}) {i.state}" + (f": {i.title}" if i.title else "")
                   for i in cat.of("media_player") if i.state not in ("", "unavailable", "unknown")]
        if playing:
            lines.append("Media: " + "; ".join(playing[:8]) + ".")
        lights = cat.of("light")
        if lights:
            on = [i.name for i in lights if i.state == "on"]
            lines.append("Lights on: " + (", ".join(on) if on else "none") + ".")
        else:
            lines.append("No lights are connected to Home Assistant yet.")
        return "\n".join(lines)

    async def run(self, cmd: Command, speaker: str, timeout_s: float) -> str:
        """Send the command and wait for Home Assistant; returns the note for the prompt."""
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        with self._lock:
            self._waiting[cmd.id] = (loop, fut)
        sent = self.bus.publish(COMMAND, cmd.payload(speaker))
        started = time.monotonic()
        if not sent:
            with self._lock:
                self._waiting.pop(cmd.id, None)
            log.warning("house command %s %s not sent: MQTT down", cmd.action, cmd.entity)
            return f"Home Assistant couldn't be reached, so '{cmd.what}' was NOT done."
        try:
            data = await asyncio.wait_for(fut, timeout_s)
        except asyncio.TimeoutError:
            with self._lock:
                self._waiting.pop(cmd.id, None)
            log.warning("house command %s %s: no answer in %.0f s", cmd.action, cmd.entity, timeout_s)
            return f"'{cmd.what}' was sent to Home Assistant, but it hasn't confirmed it yet."
        ok = data.get("ok") in (True, "true", "True")
        say = str(data.get("say") or "").strip()
        log.info("house command %s %s -> ok=%s in %.2f s: %s", cmd.action, cmd.entity, ok,
                 time.monotonic() - started, say)
        if ok:
            return f"Done: {cmd.what}." + (f" Home Assistant says: {say}" if say else "")
        return f"'{cmd.what}' did NOT work." + (f" Home Assistant says: {say}" if say else "")
