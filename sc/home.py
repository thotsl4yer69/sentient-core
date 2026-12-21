"""Cortana controls the house: KEEP's own entities, through Home Assistant, over MQTT.

Home Assistant publishes the catalog (retained, ``sc/home/catalog``): what KEEP lets Cortana
control, with names, areas and states. A request that names one of them becomes a command on
``sc/home/cmd``; KEEP's "Cortana commands" automation checks the entity against the same rule
and the action against a per-domain list, runs it, and answers on ``sc/home/result``. Cortana
is told what Home Assistant actually said, so she never claims a change that didn't happen.

Commands are found by rules, not by the model: small models are unreliable at tool calls, and a
missed command is better than a wrong one. Questions ("is the TV on?") are never commands; the
catalog's states go into the prompt so she can answer them.

Presence and occupancy ride the same catalog (Phase 6). The contract KEEP publishes:

    {"ts": <epoch>, "mode": ..., "modes": [...], "items": [...],
     "presence": {"jack": {"state": "home", "since": <epoch>, "last_seen": <epoch>},
                  "amy": "not_home"},
     "occupancy": {"lounge": {"state": "on", "since": <epoch>}, "bedroom": "off"}}

``rooms`` is optional too: the house's rooms as KEEP names them, each with its
floor and the other words people use for it, so "the family room" finds Green
Room's speaker and Cortana knows which rooms are upstairs:

    "rooms": [{"name": "Green Room", "floor": "First Floor",
               "aliases": ["Family room"]}, ...]

``presence`` values may be a bare state string or an object; ``person.*`` catalog
items count too. Only "home" is home: "not_home" and zone names are away, and
"unknown"/"unavailable" are honestly unknown — never quietly read as nobody
home. ``occupancy`` is optional and catalog-driven: publish it only for rooms
that really have occupancy sensors (``binary_sensor`` items with
``device_class: occupancy`` in the items list count too; motion sensors do
not — motion is a moment, occupancy is a state). Room keys should be the
canonical speak rooms (lounge, bedroom, bathroom, upstairs, echo pop, home
theatre) so proactive speech can route to an occupied room. ``ts`` is the
catalog's own timestamp: freshness checks (heartbeat acting, presence
wording) are only as honest as that field, so the publisher must set it.
Presence is household data: callers show it to the owner/household only.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time
import uuid
from dataclasses import dataclass, field, replace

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
    device_class: str = ""          # e.g. "occupancy" on a binary_sensor
    since: float | None = None      # when the state last changed (epoch), if published
    last_seen: float | None = None  # person.*: last seen home (epoch), if published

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


def _epoch(value) -> float | None:
    """An epoch float from a number or an ISO timestamp, or None."""
    if isinstance(value, (int, float)) and value > 0:
        return float(value)
    if isinstance(value, str) and value.strip():
        try:
            return float(value)
        except ValueError:
            pass
        try:
            from datetime import datetime

            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def ago(seconds: float) -> str:
    """'just now' / '12 minutes ago' / '3 hours ago' / '2 days ago'."""
    s = max(0, int(seconds))
    if s < 60:
        return "just now"
    if s < 3600:
        m = s // 60
        return f"{m} minute{'s' if m != 1 else ''} ago"
    if s < 86400:
        h = s // 3600
        return f"{h} hour{'s' if h != 1 else ''} ago"
    d = s // 86400
    return f"{d} day{'s' if d != 1 else ''} ago"


@dataclass
class PersonPresence:
    name: str                       # catalog key, e.g. "jack"
    state: str                      # raw HA state: home | not_home | <zone> | unknown | unavailable
    since: float | None = None      # when this state began (debounce/last-seen wording)
    last_seen: float | None = None  # last seen home, when KEEP publishes it
    entity: str = ""                # e.g. person.jack, when known

    @property
    def home(self) -> bool | None:
        """True home, False known away (not_home or a zone), None unknown."""
        state = self.state.strip().lower()
        if state == "home":
            return True
        if state in ("", "unknown", "unavailable", "none"):
            return None
        return False

    @property
    def display(self) -> str:
        return self.name.replace("_", " ").strip().title() or self.name


@dataclass
class RoomOccupancy:
    room: str                       # canonical speak room when KEEP uses one, else its own key
    occupied: bool | None           # None = sensor unknown/unavailable
    since: float | None = None


def _presence_entry(name: str, raw) -> PersonPresence:
    if isinstance(raw, dict):
        return PersonPresence(
            name=name, state=str(raw.get("state") or ""),
            since=_epoch(raw.get("since") or raw.get("last_changed")),
            last_seen=_epoch(raw.get("last_seen") or raw.get("last_seen_home")),
            entity=str(raw.get("entity") or raw.get("entity_id") or ""))
    return PersonPresence(name=name, state=str(raw or ""))


def _occupancy_entry(room: str, raw) -> RoomOccupancy:
    state, since = raw, None
    if isinstance(raw, dict):
        state = raw.get("occupied", raw.get("state"))
        since = _epoch(raw.get("since") or raw.get("last_changed"))
    if isinstance(state, bool):
        occupied: bool | None = state
    elif str(state).strip().lower() in ("on", "true", "occupied", "home", "detected"):
        occupied = True
    elif str(state).strip().lower() in ("off", "false", "clear", "empty", "not_home"):
        occupied = False
    else:
        occupied = None
    return RoomOccupancy(room=" ".join(str(room).lower().replace("_", " ").split()),
                         occupied=occupied, since=since)


@dataclass
class Room:
    name: str
    floor: str = ""
    aliases: list[str] = field(default_factory=list)

    @property
    def words(self) -> list[str]:
        """Every normalised word for this room: its name first, then aliases."""
        out = [norm(self.name)] + [norm(a) for a in self.aliases]
        return [w for i, w in enumerate(out) if w and w not in out[:i]]


def _room_entry(raw) -> Room | None:
    if isinstance(raw, str):
        raw = {"name": raw}
    if not isinstance(raw, dict) or not str(raw.get("name") or "").strip():
        return None
    aliases = raw.get("aliases") or []
    if not isinstance(aliases, list):
        aliases = []
    return Room(name=str(raw["name"]).strip(), floor=str(raw.get("floor") or "").strip(),
                aliases=[str(a).strip() for a in aliases if str(a).strip()])


@dataclass
class Catalog:
    items: list[Item]
    modes: list[str]
    mode: str
    ts: float
    # Who is home, when KEEP publishes it (Phase 6): person name -> raw state.
    # Kept as the simple map earlier phases read; presence_detail carries the
    # timestamps. Empty means presence isn't published yet, which is not the
    # same as nobody home.
    presence: dict[str, str] = field(default_factory=dict)
    presence_detail: dict[str, PersonPresence] = field(default_factory=dict)
    # Room occupancy, only when sensors exist and KEEP publishes them.
    occupancy: dict[str, RoomOccupancy] = field(default_factory=dict)
    # The house's rooms (floor plan), only when KEEP publishes them.
    rooms: list[Room] = field(default_factory=list)

    def room(self, name: str) -> Room | None:
        """The room a name or alias stands for, or None."""
        key = norm(name)
        for r in self.rooms:
            if key and key in r.words:
                return r
        return None

    def floors(self) -> list[tuple[str, list[str]]]:
        """Rooms grouped by floor, in the order KEEP published them."""
        out: dict[str, list[str]] = {}
        for r in self.rooms:
            out.setdefault(r.floor or "Other", []).append(r.name)
        return list(out.items())

    @property
    def anyone_home(self) -> bool | None:
        """True/False when presence is known, None when KEEP doesn't publish it
        yet (or every published person is unknown/unavailable)."""
        known = [p.home for p in self.presence_detail.values() if p.home is not None]
        if not known:
            return None
        return any(known)

    @property
    def occupied_rooms(self) -> list[str]:
        """Rooms whose occupancy sensor says someone is there, sorted."""
        return sorted(r.room for r in self.occupancy.values() if r.occupied)

    @classmethod
    def parse(cls, payload: bytes | str) -> Catalog:
        data = json.loads(payload)
        items = []
        for raw in data.get("items", []):
            if not isinstance(raw, dict) or "." not in str(raw.get("id", "")):
                continue
            item = Item(id=str(raw["id"]), name=str(raw.get("name") or raw["id"]),
                        domain=str(raw["id"]).split(".", 1)[0], area=str(raw.get("area") or ""),
                        state=str(raw.get("state") or ""), title=str(raw.get("title") or ""),
                        device_class=str(raw.get("device_class") or "").lower(),
                        since=_epoch(raw.get("since") or raw.get("last_changed")),
                        last_seen=_epoch(raw.get("last_seen") or raw.get("last_seen_home")))
            items.append(item)
        rooms = [r for r in (_room_entry(x) for x in data.get("rooms") or []
                             if isinstance(data.get("rooms"), list)) if r]
        by_word = {w: r for r in rooms for w in r.words}
        for item in items:
            room = by_word.get(norm(item.area)) if item.area else None
            item.aliases = _aliases(item)
            if room:  # "family room speaker" for the Green Room's speaker
                for other in room.words:
                    if other == norm(item.area):
                        continue
                    for a in _aliases(replace(item, area=other))[1:]:
                        if a not in item.aliases:
                            item.aliases.append(a)
        detail: dict[str, PersonPresence] = {}
        raw_presence = data.get("presence")
        if isinstance(raw_presence, dict):
            for key, raw in raw_presence.items():
                name = str(key).split(".", 1)[-1].strip().lower()
                if name:
                    detail[name] = _presence_entry(name, raw)
        for item in items:  # person.* items in the catalog count too
            if item.domain == "person" and item.state:
                name = item.id.split(".", 1)[1].lower()
                entry = detail.setdefault(name, PersonPresence(name=name, state=item.state,
                                                               entity=item.id))
                entry.since = entry.since if entry.since is not None else item.since
                entry.last_seen = entry.last_seen if entry.last_seen is not None else item.last_seen
                entry.entity = entry.entity or item.id
        occupancy: dict[str, RoomOccupancy] = {}
        raw_occupancy = data.get("occupancy")
        if isinstance(raw_occupancy, dict):
            for room, raw in raw_occupancy.items():
                entry = _occupancy_entry(str(room), raw)
                if entry.room:
                    occupancy[entry.room] = entry
        for item in items:  # occupancy binary_sensors count; motion sensors do not
            if item.domain != "binary_sensor":
                continue
            if item.device_class != "occupancy" and "occupancy" not in norm(item.name) \
                    and "occupancy" not in item.id:
                continue
            room = " ".join(norm(item.area).split()) if item.area else \
                re.sub(r"\boccupancy\b", "", norm(item.name)).strip()
            if room and room not in occupancy:
                occupancy[room] = _occupancy_entry(room, {"state": item.state, "since": item.since})
        return cls(items=items, modes=[str(m) for m in data.get("modes", [])],
                   mode=str(data.get("mode") or ""),
                   ts=float(data.get("ts") or time.time()),
                   presence={name: p.state for name, p in detail.items()},
                   presence_detail=detail, occupancy=occupancy, rooms=rooms)

    def of(self, *domains: str) -> list[Item]:
        return [i for i in self.items if i.domain in domains]


# ── presence rendering (Phase 6) ──────────────────────────────────────────
# One helper, used by the prompt's "Right now", the heartbeat and the
# who's-home answer, so the wording — and its honesty about unknown, stale
# and just-changed (flapping) presence — is the same everywhere.

PRESENCE_DEBOUNCE_S = 120.0   # a change this fresh is "just changed", not settled fact
PRESENCE_STALE_S = 300.0      # catalog older than this: presence is last-known, not now


def _person_words(p: PersonPresence, now: float, debounce_s: float) -> str:
    just = p.since is not None and 0 <= now - p.since < debounce_s
    if p.home is True:
        words = f"{p.display} is home"
        if just:
            words += " (just arrived; presence can flap for a minute)"
        elif p.since is not None and now - p.since >= 3600:
            words += f" (home for {ago(now - p.since).removesuffix(' ago')})"
        return words
    if p.home is False:
        zone = p.state.strip()
        words = (f"{p.display} is away" if zone.lower() in ("not_home", "away", "")
                 else f"{p.display} is at {zone}")
        if just:
            words += " (just left; presence can flap for a minute)"
        elif p.last_seen is not None:
            words += f" (last seen home {ago(now - p.last_seen)})"
        elif p.since is not None:
            words += f" (away for {ago(now - p.since).removesuffix(' ago')})"
        return words
    return f"{p.display}'s presence is unknown ({p.state or 'no state'})"


def render_presence(cat: Catalog | None, now: float | None = None, *,
                    debounce_s: float = PRESENCE_DEBOUNCE_S,
                    stale_s: float = PRESENCE_STALE_S) -> str:
    """The presence line for a prompt, or the honest unknown when KEEP doesn't
    publish presence (or no catalog has arrived). A stale catalog is said as
    last-known with its age, never as now."""
    now = time.time() if now is None else now
    if cat is None:
        return "Who is home: unknown (Home Assistant hasn't sent a house catalog)."
    if not cat.presence_detail:
        return ("Who is home: unknown — Home Assistant doesn't publish presence to you yet. "
                "Unknown is not nobody home; don't guess from House Mode.")
    people = "; ".join(_person_words(cat.presence_detail[name], now, debounce_s)
                       for name in sorted(cat.presence_detail))
    age = now - cat.ts
    if age > stale_s:
        return (f"Who is home: last known {ago(age)} (house catalog is stale, so this may "
                f"have changed) — {people}.")
    return f"Home now: {people}."


def render_occupancy(cat: Catalog | None, now: float | None = None, *,
                     stale_s: float = PRESENCE_STALE_S) -> str:
    """The occupancy line, or "" when no occupancy sensors are published —
    absence of sensors is not a claim about rooms, so it costs no tokens."""
    if cat is None or not cat.occupancy:
        return ""
    now = time.time() if now is None else now
    occupied = cat.occupied_rooms
    clear = sorted(r.room for r in cat.occupancy.values() if r.occupied is False)
    parts = []
    if occupied:
        parts.append("occupied: " + ", ".join(occupied))
    if clear:
        parts.append("clear: " + ", ".join(clear))
    if not parts:
        parts.append("all sensors unknown")
    stale = f" (catalog {ago(now - cat.ts)}, may have changed)" if now - cat.ts > stale_s else ""
    return f"Room occupancy sensors{stale}: " + "; ".join(parts) + \
        ". Sensors can miss someone sitting still."


_PRESENCE_QUESTION = re.compile(
    r"^(?:hey[, ]+|cortana[, ]+)?(?:"
    r"(?:who(?:'s| is| are)? (?:at )?home|who(?:'s| is) in(?: the house)?|"
    r"is (?:anyone|anybody|someone|somebody) (?:at )?home|anyone home|"
    r"is (?P<name>[a-z][a-z' -]{0,24}?) (?:at )?home|"
    r"is (?P<name2>[a-z][a-z' -]{0,24}?) (?:away|out)|"
    r"where is (?P<name3>[a-z][a-z' -]{0,24}?))"
    r")\s*\??$",
    re.IGNORECASE,
)


def parse_presence_question(text: str, known: set[str] | None = None) -> str | None:
    """A who's-home question, by rules: "" for everyone, a person key for one
    person, or None. "Where is X?" only counts when X is a published person
    (or the owner name the caller passes in ``known``), so "where is my
    phone?" stays an ordinary question."""
    m = _PRESENCE_QUESTION.match(" ".join(text.strip().split()))
    if not m:
        return None
    name = (m.group("name") or m.group("name2") or m.group("name3") or "").strip().lower()
    name = re.sub(r"^(?:the|my) ", "", name)
    if not name:
        return ""
    key = name.replace(" ", "_")
    if m.group("name3") and known is not None and key not in known and name not in known:
        return None
    return key


def whos_home_answer(cat: Catalog | None, now: float | None = None, *, name: str = "",
                     debounce_s: float = PRESENCE_DEBOUNCE_S,
                     stale_s: float = PRESENCE_STALE_S) -> str:
    """The deterministic who's-home answer (the note the model relays). Honest
    unknown when presence isn't published; last-known wording when stale."""
    now = time.time() if now is None else now
    if cat is None:
        return ("I don't know who's home: Home Assistant hasn't sent me a house catalog, "
                "so I have no presence to read.")
    if not cat.presence_detail:
        return ("I don't know who's home: Home Assistant doesn't publish presence "
                "(person entities) to me yet, so I can't tell — that isn't the same as "
                "nobody being home.")
    age = now - cat.ts
    stale = (f" That was last known {ago(age)} and the house catalog is stale, "
             "so it may have changed.") if age > stale_s else ""
    if name:
        person = cat.presence_detail.get(name) or cat.presence_detail.get(name.replace("_", " "))
        if person is None:
            known = ", ".join(p.display for p in
                              (cat.presence_detail[k] for k in sorted(cat.presence_detail)))
            return (f"I don't have presence for {name.replace('_', ' ').title()}: Home Assistant "
                    f"only publishes {known} to me, so I can't say where they are.")
        return _person_words(person, now, debounce_s) + "." + stale
    home = [p for p in cat.presence_detail.values() if p.home is True]
    away = [p for p in cat.presence_detail.values() if p.home is False]
    unknown = [p for p in cat.presence_detail.values() if p.home is None]
    if home and not away and not unknown:
        answer = "; ".join(_person_words(p, now, debounce_s) for p in
                           sorted(home, key=lambda p: p.name)) + "."
    elif home:
        answer = ("Home: " + ", ".join(sorted(p.display for p in home)) + ". "
                  + "; ".join(_person_words(p, now, debounce_s) for p in
                              sorted(away + unknown, key=lambda p: p.name)) + ".")
    elif away and not unknown:
        answer = "Nobody published to me is home. " + \
            "; ".join(_person_words(p, now, debounce_s) for p in
                      sorted(away, key=lambda p: p.name)) + "."
    else:
        answer = "; ".join(_person_words(p, now, debounce_s) for p in
                           sorted(cat.presence_detail.values(), key=lambda p: p.name)) + "."
    occupied = render_occupancy(cat, now, stale_s=stale_s)
    if occupied and age <= stale_s:
        answer += " " + occupied
    return answer + stale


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

    def presence_line(self, now: float | None = None, *,
                      debounce_s: float = PRESENCE_DEBOUNCE_S,
                      stale_s: float = PRESENCE_STALE_S) -> str:
        """Who is home, for the prompt's "Right now" (Phase 6). Reads the last
        catalog however old, so a stale one is worded as last-known with its
        age instead of silently vanishing. Household data: the caller decides
        whether this conversation may see it."""
        return render_presence(self._catalog, now, debounce_s=debounce_s, stale_s=stale_s)

    def occupancy_line(self, now: float | None = None, *,
                       stale_s: float = PRESENCE_STALE_S) -> str:
        return render_occupancy(self._catalog, now, stale_s=stale_s)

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

    def describe(self, enabled_tasks: set[str] | None = None, *,
                 include_occupancy: bool = True) -> str | None:
        """For the prompt: what she can control, and the house right now.

        ``enabled_tasks`` is the task registry's enabled set (sc/tasks.py):
        a disabled speak/house_scene task is not claimed here either. None
        keeps the pre-registry behaviour (claim what the catalog shows).
        ``include_occupancy=False`` for conversations a guest is part of:
        occupancy is household data, like presence."""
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
        if cat.rooms:
            lines.append("Rooms: " + "; ".join(f"{floor}: {', '.join(names)}"
                                               for floor, names in cat.floors()) + ".")
        # Presence itself lives in the prompt's "Right now" (presence_line),
        # so it isn't repeated here; occupancy and catalog freshness are
        # house state and belong with the house. Freshness is only spelled
        # out once the catalog is old enough to matter (KEEP republishes
        # every minute; a fresh catalog costs no tokens saying so).
        occupancy = render_occupancy(cat) if include_occupancy else ""
        if occupancy:
            lines.append(occupancy)
        age = time.time() - cat.ts
        if age > 180:
            lines.append(f"House catalog last updated {ago(age)}; treat the states "
                         "above as possibly stale.")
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
