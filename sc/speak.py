"""Cortana speaks through a house speaker (Phase 1: speak through any speaker).

Rules first, like ``sc/media.py``: "tell the lounge dinner's ready", "announce in the
bathroom that the bath is full", "say we're leaving in five minutes" (the default room).
Questions never speak ("what did you say in the lounge?", "tell me a joke"), and neither
does small talk that merely contains the word "say".

Speech itself is rendered in Home Assistant, not here. A request that passes the
guardrails becomes one ``sc/home/cmd`` command for ``script.keep_cortana_speak`` with
``{target, text, speak_via, volume, room}``; KEEP's automation re-checks the script and
the speaker allowlist, the script branches on ``speak_via`` (``alexa`` announce on an
Echo, ``tts`` Piper through ``tts.speak``, ``announce`` a TTS media source played with
``announce: true``), and the result comes back on ``sc/home/result``. Echoes cannot play
arbitrary audio, so Echo rooms hear Alexa's voice; a player that supports arbitrary
audio can be set to ``tts``/``announce`` per speaker in config and hears Piper instead.
The reply is built from what Home Assistant actually said: a speaker that didn't answer
is reported as not having answered, never as having spoken.

Guardrails live here, in code, before anything is sent:

* quiet hours / active hours, a daily cap and presence gating apply to *proactive*
  speech (her own notices). A message a person just dictated is auto-tier and speaks
  when asked; timers and genuine alerts (``priority="high"``) are exempt from the
  hours and the cap.
* presence comes from the catalog when KEEP publishes it (``person.*`` items
  or a top-level ``presence`` map, Phase 6), never guessed: unknown presence
  allows proactive speech inside the hours and cap, known-away blocks it and
  the caller falls back to a notification. Known room occupancy routes her
  own notices to an occupied room (``choose_room``); a room a person named
  is never rerouted.
* a per-room volume cap, a maximum length (refused, never silently truncated) and a
  per-room rate limit so a looping job can't chant at the house.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

from sc.home import Command
from sc.media import SPEAKERS

log = logging.getLogger("sc.speak")

SCRIPT = "script.keep_cortana_speak"
SPEAK_VIA = ("alexa", "tts", "announce")

# Canonical room names (the tool enum, config keys, notice ``room``) by speaker entity.
# The entities and the words people use for them come from sc/media.py:SPEAKERS, so
# "play jazz in the bathroom" and "tell the bathroom ..." mean the same speaker.
ROOM_BY_ENTITY = {
    "media_player.bathroom": "bathroom",
    "media_player.downstairs": "bedroom",
    "media_player.upstairs": "upstairs",
    "media_player.jack_s_2nd_echo_pop": "echo pop",
    "media_player.home_theater": "home theatre",
    "media_player.lounge_party_time": "lounge",
}
ROOMS = tuple(ROOM_BY_ENTITY[entity] for _pattern, entity in SPEAKERS if entity in ROOM_BY_ENTITY)
ENTITY_BY_ROOM = {room: entity for entity, room in ROOM_BY_ENTITY.items()}
# Extra words for a room, beyond the SPEAKERS patterns (config and the tool enum use
# the canonical names; people say these).
ROOM_ALIASES = {
    "downstairs": "bedroom",
    "my room": "echo pop",
    "living room": "lounge",
    "everywhere": "lounge",
    "party": "lounge",
    "home theater": "home theatre",
    "theatre": "home theatre",
    "theater": "home theatre",
}


def room_for(text: str) -> str:
    """The canonical room named in ``text`` (lower-cased words), or ""."""
    t = " ".join(text.lower().split())
    if t in ROOM_ALIASES:
        return ROOM_ALIASES[t]
    if t in ENTITY_BY_ROOM:
        return t
    for pattern, entity in SPEAKERS:
        if re.search(pattern, t):
            return ROOM_BY_ENTITY.get(entity, "")
    return ""


def entity_for(room: str) -> str:
    return ENTITY_BY_ROOM.get(room_for(room) or room, "")


# Where her own notices prefer to land when occupancy offers a choice:
# shared rooms first, private rooms last.
_ROOM_PREFERENCE = ("lounge", "home theatre", "upstairs", "echo pop", "bedroom", "bathroom")


def choose_room(preferred: str, occupied_rooms) -> tuple[str, str]:
    """(room, why) for a proactive notice: the preferred/default room when it
    is occupied or occupancy is unknown, else an occupied room. Occupancy
    keys that don't name a speak room are ignored — routing only ever lands
    on a speaker she has. ``why`` is recorded on the notice, not spoken."""
    preferred = room_for(preferred) or preferred or "lounge"
    occupied = {room_for(str(r)) for r in occupied_rooms or ()}
    occupied.discard("")
    if not occupied:
        return preferred, "occupancy unknown; default room"
    if preferred in occupied:
        return preferred, f"{preferred} is occupied"
    for room in _ROOM_PREFERENCE:
        if room in occupied:
            return room, f"{room} is occupied ({preferred} is clear)"
    return preferred, "occupancy unknown; default room"


# ── parsing ──────────────────────────────────────────────────────────────

_POLITE = re.compile(
    r"^(?:(?:hey|ok|okay|yo)[, ]+)?(?:cortana[, ]+)?"
    r"(?:(?:can|could|would|will) you\s+|please\s+)*",
    re.IGNORECASE,
)
_QUESTION = re.compile(
    r"^(?:is|are|was|were|what|whats|what's|which|who|whos|who's|why|how|when|where|does|did|has|have)\b",
    re.IGNORECASE,
)
# Room words as people say them, longest first so "home theatre" beats "theatre".
_ROOM_WORDS = sorted(
    {*ROOMS, *ROOM_ALIASES, "bath room", "bed room"},
    key=len, reverse=True,
)
_ROOM = r"(?:" + "|".join(re.escape(w).replace(r"\ ", r" ?") for w in _ROOM_WORDS) + r")"
_EVERYONE = r"(?:everyone|everybody|the house|the whole house)"

# "tell the lounge dinner's ready" / "tell everyone dinner's ready"
_TELL = re.compile(
    rf"^tell\s+(?:the\s+)?(?P<room>{_ROOM}|{_EVERYONE})\b\s*(?:that\s+|[:,]\s*)?(?P<msg>.+)$",
    re.IGNORECASE | re.DOTALL,
)
# "announce in the bathroom that ..." / "say to the lounge: ..." / "announce dinner's ready"
_SAY_ROOM_FIRST = re.compile(
    rf"^(?:announce|say|broadcast)\s+(?:in|to|through|on)\s+(?:the\s+)?(?P<room>{_ROOM}|{_EVERYONE})\b"
    rf"\s*(?:that\s+|[:,]\s*)?(?P<msg>.+)$",
    re.IGNORECASE | re.DOTALL,
)
_SAY = re.compile(r"^(?:announce|say|broadcast)\s+(?:that\s+)?(?P<msg>.+)$", re.IGNORECASE | re.DOTALL)
# "in the lounge, say dinner's ready" / "use the bathroom speaker to say ..."
_ROOM_FIRST = re.compile(
    rf"^(?:in|through|on)\s+(?:the\s+)?(?P<room>{_ROOM})\b\s*[:,]?\s*"
    rf"(?:announce|say|tell\s+(?:them|everyone|everybody))\s+(?:that\s+)?(?P<msg>.+)$",
    re.IGNORECASE | re.DOTALL,
)
_USE_SPEAKER = re.compile(
    rf"^use\s+(?:the\s+)?(?P<room>{_ROOM})\s+speaker\s+to\s+(?:announce|say)\s+(?:that\s+)?(?P<msg>.+)$",
    re.IGNORECASE | re.DOTALL,
)
# "... in the lounge" at the end names the room, not part of the message.
_TRAILING_ROOM = re.compile(
    rf"^(?P<msg>.+?)\s+(?:in|to|through|on)\s+(?:the\s+)?(?P<room>{_ROOM})$",
    re.IGNORECASE | re.DOTALL,
)
_VOLUME = re.compile(
    r"\s+(?:at\s+(?:volume\s+)?(\d{1,3})(?:\s*(?:%|percent))?(?:\s+volume)?|quietly|softly|loudly)$",
    re.IGNORECASE,
)
# Sayings that contain a speak verb but ask Cortana, not the house.
_NOT_SPEAK = re.compile(
    r"^(?:tell me\b|say (?:hello|hi|thanks|thank you|that again|it again|goodbye|good ?night to)\b|"
    r"announce (?:yourself|that you)\b)",
    re.IGNORECASE,
)


@dataclass
class SpeakRequest:
    room: str                      # canonical room name
    message: str                   # exactly what to say (the person's words, for dictated speech)
    source: str = "dictated"       # dictated | tool | proactive | notice
    priority: str = "normal"       # normal | high (timers, genuine alerts)
    volume: float | None = None    # requested 0-1; the cap is applied in code

    @property
    def entity(self) -> str:
        return entity_for(self.room)

    @property
    def proactive(self) -> bool:
        return self.source in ("proactive", "notice")


def _tidy(message: str) -> tuple[str, float | None]:
    """The message as spoken, plus a requested volume if the words asked for one."""
    msg = " ".join(message.split()).strip(" ,:")
    volume: float | None = None
    m = _VOLUME.search(msg)
    if m:
        if m.group(1):
            volume = min(100, int(m.group(1))) / 100
        elif m.group(0).strip().lower() in ("quietly", "softly"):
            volume = 0.3
        else:
            volume = 0.8
        msg = msg[: m.start()].strip(" ,:")
    if len(msg) >= 2 and msg[0] == msg[-1] and msg[0] in "\"'“”":
        msg = msg[1:-1].strip()
    return msg, volume


def parse(text: str, default_room: str = "lounge") -> SpeakRequest | None:
    """A speak request the words clearly ask for, or None (house rules and the model go next).

    The message is the person's own words, kept as written apart from whitespace, a
    trailing room/volume phrase, and surrounding quotes. A dictated question ("tell
    the lounge is dinner ready?") still speaks; a question *to Cortana* never does.
    """
    polite = bool(re.match(r"(?:(?:hey|ok|okay|yo)[, ]+)?(?:cortana[, ]+)?(?:can|could|would|will) you\b",
                           text.strip(), re.IGNORECASE))
    t = _POLITE.sub("", text.strip(), count=1).strip()
    if not t or _QUESTION.match(t) or _NOT_SPEAK.match(t):
        return None
    room = ""
    message = ""
    for pattern in (_TELL, _SAY_ROOM_FIRST, _ROOM_FIRST, _USE_SPEAKER):
        m = pattern.match(t)
        if m:
            room = room_for(m.group("room")) or "lounge"
            message = m.group("msg")
            break
    if not message:
        m = _SAY.match(t)
        if not m:
            return None
        message = m.group("msg")
        trailing = _TRAILING_ROOM.match(message.strip().rstrip(".!"))
        if trailing and len(trailing.group("msg").split()) >= 2:
            room = room_for(trailing.group("room"))
            message = trailing.group("msg")
    if polite and message.rstrip().endswith("?"):
        # "can you tell everyone dinner's ready?" — the ? belongs to the ask,
        # not the dictated message (a dictated question keeps its own ?).
        message = message.rstrip()[:-1]
    message, volume = _tidy(message)
    if len(message) < 2 or message.lower() in ("something", "anything", "it", "that"):
        return None
    room = room or room_for(default_room) or "lounge"
    return SpeakRequest(room=room, message=message, volume=volume)


def wants_speak(text: str) -> bool:
    """Worth offering the speak tool: the rules found a request, or the words name a
    room with a speak verb but no clear message for the rules to take."""
    if parse(text) is not None:
        return True
    t = _POLITE.sub("", text.strip(), count=1)
    if _QUESTION.match(t) or _NOT_SPEAK.match(t):
        return False
    return bool(re.search(rf"\b(?:tell|announce|say|broadcast)\b[^.?!]{{0,40}}\b(?:the\s+)?{_ROOM}\b",
                          t, re.IGNORECASE))


# ── guardrails and the command round trip ────────────────────────────────

def _pairs(raw, what: str) -> dict[str, str]:
    """Config pairs like ("bathroom:alexa", "lounge:tts") -> {room: value}."""
    out: dict[str, str] = {}
    for entry in raw or ():
        key, sep, value = str(entry).partition(":")
        room = room_for(key.strip()) or key.strip().lower()
        if not sep or room not in ENTITY_BY_ROOM or not value.strip():
            raise ValueError(f"{what} entries must look like 'lounge:alexa' with a known room, got {entry!r}")
        out[room] = value.strip().lower()
    return out


def in_hours(spec: str, local: datetime) -> bool:
    """ "08:00-22:00" -> True between those times (a span past midnight works too)."""
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*", spec or "")
    if not m:
        return True
    start = int(m.group(1)) * 60 + int(m.group(2))
    end = int(m.group(3)) * 60 + int(m.group(4))
    now = local.hour * 60 + local.minute
    return start <= now < end if start <= end else (now >= start or now < end)


@dataclass
class Speaker:
    """Speak config plus the small amount of state the guardrails need.

    State is RAM-only, like the heartbeat's: a restart resets the daily proactive
    count and the rate limit. That is accepted for Phase 1 (the heartbeat cap has the
    same property); persisting it belongs with the actions log in a later phase.
    """

    settings: object                       # sc.config.Settings (duck-typed for tests)
    clock: object = time.time              # callable -> epoch seconds; tests pin it
    _last_spoke: dict[str, float] = field(default_factory=dict)
    _proactive_day: str = ""
    _proactive_count: int = 0

    def __post_init__(self) -> None:
        s = self.settings
        self.enabled = bool(getattr(s, "speak", True))
        self.default_room = room_for(str(getattr(s, "speak_default_room", "lounge"))) or "lounge"
        self.active_hours = str(getattr(s, "speak_active_hours", "08:00-22:00"))
        self.proactive_max_per_day = int(getattr(s, "speak_proactive_max_per_day", 4))
        self.max_chars = int(getattr(s, "speak_max_chars", 240))
        self.min_interval_s = float(getattr(s, "speak_min_interval_s", 10.0))
        self.volume = float(getattr(s, "speak_volume", 0.5))
        self.volume_cap = float(getattr(s, "speak_volume_cap", 0.7))
        self._via = _pairs(getattr(s, "speak_via", ()), "speak_via")
        for room, via in self._via.items():
            if via not in SPEAK_VIA:
                raise ValueError(f"speak_via for {room} must be one of {SPEAK_VIA}, got {via!r}")
        self._caps = {}
        for room, cap in _pairs(getattr(s, "speak_volume_caps", ()), "speak_volume_caps").items():
            try:
                self._caps[room] = float(cap)
            except ValueError:
                raise ValueError(f"speak_volume_caps for {room} must be a number 0-1, got {cap!r}") from None
            if not 0.0 < self._caps[room] <= 1.0:
                raise ValueError(f"speak_volume_caps for {room} must be 0-1, got {cap!r}")
        self.tz = ZoneInfo(str(getattr(s, "timezone", "Australia/Melbourne")))

    # -- config lookups ----------------------------------------------------
    def speak_via(self, room: str) -> str:
        """How this room is spoken through. Echoes default to Alexa announce; a room
        set to tts/announce in config hears Piper where the player supports it."""
        return self._via.get(room, "alexa")

    def capped_volume(self, room: str, requested: float | None = None) -> float:
        cap = min(self.volume_cap, self._caps.get(room, 1.0))
        wanted = self.volume if requested is None else requested
        return round(max(0.0, min(wanted, cap)), 2)

    def command_data(self, req: SpeakRequest) -> dict:
        return {
            "target": req.entity,
            "text": req.message,
            "speak_via": self.speak_via(req.room),
            "volume": self.capped_volume(req.room, req.volume),
            "room": req.room,
        }

    def notice_fields(self, req: SpeakRequest, *, speak: bool, reason: str = "") -> dict:
        """Fields for an ``sc/cortana/notice`` payload: the HA automation speaks the
        notice through script.keep_cortana_speak when ``speak`` is true, and only
        shows a notification otherwise. Backwards-compatible extra fields."""
        data = self.command_data(req)
        return {"kind": req.source, "room": req.room, "priority": req.priority,
                "speak": speak, "target": data["target"], "speak_via": data["speak_via"],
                "volume": data["volume"], **({"speak_reason": reason} if reason else {})}

    # -- guardrails ---------------------------------------------------------
    def refusal(self, req: SpeakRequest, *, now: float | None = None,
                presence: bool | None = None) -> str:
        """Why this must not speak right now, in plain words, or "" if it may.

        ``presence`` is True (someone home), False (known away) or None (not known
        yet); only proactive speech is gated on it, and unknown allows.
        """
        now = self.clock() if now is None else now
        if not self.enabled:
            return "Speaking through the house speakers is switched off (speak = false), so nothing was said."
        if req.room not in ENTITY_BY_ROOM:
            return f"I don't have a speaker called '{req.room}', so nothing was said. Rooms: {', '.join(ROOMS)}."
        if not req.message.strip():
            return "There was nothing to say, so nothing was said."
        if len(req.message) > self.max_chars:
            return (f"That message is {len(req.message)} characters, over the {self.max_chars}-character "
                    "limit for speaking through a speaker, so nothing was said. A shorter version would work.")
        if req.proactive and req.priority != "high":
            local = datetime.fromtimestamp(now, self.tz)
            if not in_hours(self.active_hours, local):
                return (f"It's outside the hours for speaking up unprompted ({self.active_hours}), "
                        "so I didn't say it out loud.")
            if presence is False:
                return "Nobody's home, so I didn't say it out loud; it went as a notification instead."
            day = local.strftime("%Y-%m-%d")
            count = self._proactive_count if day == self._proactive_day else 0
            if count >= self.proactive_max_per_day:
                return (f"I've already spoken up {count} times today (the limit is "
                        f"{self.proactive_max_per_day}), so I didn't say it out loud.")
        if req.priority != "high":
            last = self._last_spoke.get(req.room)
            if last is not None and now - last < self.min_interval_s:
                return (f"I only just spoke in the {req.room}, so I didn't say that as well. "
                        "Give it a few seconds and ask again if it still needs saying.")
        return ""

    def _record(self, req: SpeakRequest, now: float) -> None:
        self._last_spoke[req.room] = now
        if req.proactive and req.priority != "high":
            day = datetime.fromtimestamp(now, self.tz).strftime("%Y-%m-%d")
            if day != self._proactive_day:
                self._proactive_day, self._proactive_count = day, 0
            self._proactive_count += 1

    def proactive_decision(self, message: str, *, now: float | None = None,
                           presence: bool | None = None, room: str = "",
                           priority: str = "normal") -> tuple[SpeakRequest, str]:
        """(request, refusal) for one of her own notices, without sending anything.
        The caller publishes the notice either way; ``speak`` follows the refusal."""
        req = SpeakRequest(room=room_for(room) or self.default_room, message=message,
                           source="proactive", priority=priority)
        return req, self.refusal(req, now=now, presence=presence)

    def record_notice(self, req: SpeakRequest, *, now: float | None = None) -> None:
        """Count a proactive notice the HA automation was told to speak. Counted when
        published, not when confirmed: if HA is down the cap still holds."""
        self._record(req, self.clock() if now is None else now)

    # -- the round trip ------------------------------------------------------
    async def speak(self, home, req: SpeakRequest, speaker: str, wait: float, *,
                    now: float | None = None, presence: bool | None = None) -> str:
        """Send one announcement through KEEP and return the honest note for the prompt.

        ``home`` is sc.home.HomeControl (or None). The KEEP script must be in the
        catalog: without it nothing is sent and she says it isn't set up, rather than
        firing a command KEEP will refuse or, worse, claiming she spoke.
        """
        now = self.clock() if now is None else now
        refused = self.refusal(req, now=now, presence=presence)
        if refused:
            log.info("speak refused (%s, %s): %s", req.room, req.source, refused)
            return refused
        if home is None:
            return ("Home Assistant isn't connected, so nothing was said in the "
                    f"{req.room}. (home_control needs to be on.)")
        catalog = home.catalog
        if catalog is None:
            return ("Home Assistant hasn't sent a fresh catalog, so I can't tell whether "
                    f"speaking is set up; nothing was said in the {req.room}.")
        if not any(item.id == SCRIPT for item in catalog.of("script")):
            return (f"Speaking through the speakers isn't set up in Home Assistant yet "
                    f"({SCRIPT} isn't in KEEP's catalog), so nothing was said in the {req.room}.")
        target = next((i for i in catalog.of("media_player") if i.id == req.entity), None)
        if target is not None and target.state in ("unavailable", "unknown"):
            return (f"The {req.room} speaker didn't answer (Home Assistant has it as "
                    f"{target.state}), so nothing was said there.")
        via = self.speak_via(req.room)
        voice = "Alexa's voice" if via == "alexa" else "my Piper voice"
        what = f"say '{req.message}' in the {req.room}"
        cmd = Command(SCRIPT, SCRIPT, what, self.command_data(req))
        note = await home.run(cmd, speaker, wait)
        if note.startswith("Done:"):
            self._record(req, now)
            return f"Done: said '{req.message}' in the {req.room} (through the speaker, in {voice})."
        if "hasn't confirmed" in note:
            # It may well have spoken; count it so the caps and rate limit still hold,
            # and say plainly that it is unconfirmed.
            self._record(req, now)
            return (f"'{req.message}' was sent to the {req.room} speaker, but Home Assistant "
                    "hasn't confirmed it yet, so I can't say for sure it was heard.")
        return (f"The {req.room} speaker didn't answer, so '{req.message}' was NOT said there. "
                + note)
