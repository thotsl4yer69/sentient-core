"""Speak through any speaker (sc/speak.py): rules, guardrails, honest failure.

No Home Assistant: a fake bus answers (or refuses, or stays silent) like KEEP's
automation would, following tests/sc/test_home.py.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from sc import speak
from sc.config import Settings
from sc.home import RESULT, HomeControl
from sc.home import parse as parse_house
from sc.speak import Speaker, SpeakRequest, parse, wants_speak
from sc.tools import ToolContext, registry, t_speak

TZ = ZoneInfo("Australia/Melbourne")
NOON = datetime(2026, 12, 17, 12, 0, tzinfo=TZ).timestamp()
LATE = datetime(2026, 12, 17, 23, 0, tzinfo=TZ).timestamp()

HOUSE = {
    "mode": "Home",
    "modes": ["Home", "Away", "Night"],
    "items": [
        {"id": "script.keep_cortana_speak", "name": "KEEP: Cortana speak", "state": "off"},
        {"id": "script.keep_movie_mode", "name": "KEEP: Movie mode", "state": "off"},
        {"id": "media_player.lounge_party_time", "name": "Party Time", "area": "Lounge", "state": "idle"},
        {"id": "media_player.bathroom", "name": "Bathroom", "area": "Bathroom", "state": "idle"},
        {"id": "media_player.downstairs", "name": "Bedroom", "area": "Bedroom", "state": "unavailable"},
    ],
}


def settings(**over):
    return replace(Settings(), **over)


class FakeBus:
    def __init__(self, answer=True):
        self.handlers = {}
        self.sent = []
        self.answer = answer

    def subscribe(self, topic, handler):
        self.handlers[topic] = handler

    def publish(self, topic, payload, retain=False, qos=1):
        self.sent.append((topic, payload))
        if topic == "sc/home/cmd" and self.answer is not None:
            data = json.loads(payload)
            reply = json.dumps({"id": data["id"], "ok": self.answer,
                                "say": "" if self.answer else "speaker not allowed"}).encode()
            asyncio.get_event_loop().call_later(
                0, lambda: self.handlers[RESULT](RESULT, reply))
        return True


def home_with(bus, house=None):
    home = HomeControl(bus)
    home._on_catalog("sc/home/catalog",
                     json.dumps({**(house or HOUSE), "ts": time.time()}).encode())
    return home


def commands(bus):
    return [json.loads(p) for t, p in bus.sent if t == "sc/home/cmd"]


# ── parsing ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text,room,message", [
    ("tell the lounge dinner's ready", "lounge", "dinner's ready"),
    ("Cortana, tell the lounge that dinner is ready", "lounge", "dinner is ready"),
    ("can you tell everyone dinner's ready?", "lounge", "dinner's ready"),
    ("announce in the bathroom that the bath is full", "bathroom", "the bath is full"),
    ("say to the bedroom: time to get up", "bedroom", "time to get up"),
    ("announce dinner's ready", "lounge", "dinner's ready"),          # default room
    ("say we're leaving in five minutes", "lounge", "we're leaving in five minutes"),
    ("announce dinner's ready in the upstairs", "upstairs", "dinner's ready"),
    ("in the lounge, say dinner's ready", "lounge", "dinner's ready"),
    ("use the echo pop speaker to say the timer's done", "echo pop", "the timer's done"),
    ("tell my room the washing is done", "echo pop", "the washing is done"),
    ("tell the home theater the film is starting", "home theatre", "the film is starting"),
    ("tell the lounge is dinner ready?", "lounge", "is dinner ready?"),  # dictated question speaks
])
def test_parse(text, room, message):
    request = parse(text)
    assert request is not None, text
    assert (request.room, request.message) == (room, message)
    assert request.entity == speak.ENTITY_BY_ROOM[room]


def test_parse_default_room_and_volume():
    request = parse("announce dinner's ready", default_room="bathroom")
    assert request.room == "bathroom"
    request = parse("tell the lounge dinner's ready at volume 90")
    assert (request.message, request.volume) == ("dinner's ready", 0.9)
    request = parse("tell the bedroom goodnight quietly")
    assert (request.message, request.volume) == ("goodnight", 0.3)


@pytest.mark.parametrize("text", [
    "what did you say in the lounge?",
    "tell me a joke",
    "tell me about the lounge",
    "how do you say dinner in French?",
    "say hello to Jack",
    "say that again",
    "is the lounge speaker on?",
    "play some jazz in the bathroom",
    "pause the tv",
    "hello",
])
def test_questions_and_chat_never_speak(text):
    assert parse(text) is None
    assert not wants_speak(text)


def test_wants_speak_for_tool_routing():
    assert wants_speak("tell the lounge dinner's ready")
    assert not wants_speak("what's the weather")


def test_speak_script_is_not_a_scene():
    house = {**HOUSE, "ts": time.time()}
    from sc.home import Catalog
    catalog = Catalog.parse(json.dumps(house))
    assert parse_house("cortana speak", catalog) is None
    assert "speak a message through the house speakers" in home_with(FakeBus()).describe()


# ── guardrails ───────────────────────────────────────────────────────────

def test_volume_cap_and_speak_via_config():
    speaker = Speaker(settings(speak_via=("bathroom:tts", "lounge:announce"),
                               speak_volume_caps=("bedroom:0.4",)))
    assert speaker.speak_via("bathroom") == "tts"
    assert speaker.speak_via("lounge") == "announce"
    assert speaker.speak_via("upstairs") == "alexa"        # Echo default
    assert speaker.capped_volume("lounge", 0.95) == 0.7    # global cap
    assert speaker.capped_volume("bedroom", 0.95) == 0.4   # per-room cap
    assert speaker.capped_volume("lounge") == 0.5          # configured volume
    with pytest.raises(ValueError):
        Speaker(settings(speak_via=("lounge:shout",)))
    with pytest.raises(ValueError):
        Speaker(settings(speak_via=("kitchen:alexa",)))


def test_proactive_quiet_hours_presence_and_cap():
    speaker = Speaker(settings())
    _request, refused = speaker.proactive_decision("The bins go out tonight.", now=LATE)
    assert "outside the hours" in refused
    # A dictated message at the same hour is auto-tier and speaks when asked.
    assert speaker.refusal(SpeakRequest("lounge", "dinner's ready"), now=LATE) == ""
    # Timers/alerts are exempt from the hours.
    _req, refused = speaker.proactive_decision("Timer done.", now=LATE, priority="high")
    assert refused == ""
    # Presence: known away blocks, unknown (not published yet) allows.
    _req, refused = speaker.proactive_decision("Hello.", now=NOON, presence=False)
    assert "Nobody's home" in refused
    _req, refused = speaker.proactive_decision("Hello.", now=NOON, presence=None)
    assert refused == ""
    # Daily cap: four spoken notices, the fifth is refused.
    for i in range(4):
        req, refused = speaker.proactive_decision(f"Notice {i}.", now=NOON + i * 60)
        assert refused == ""
        speaker.record_notice(req, now=NOON + i * 60)
    _req, refused = speaker.proactive_decision("One more.", now=NOON + 3600)
    assert "already spoken up 4 times" in refused


def test_max_length_and_rate_limit():
    speaker = Speaker(settings())
    long_message = "word " * 60
    assert "over the 240-character limit" in speaker.refusal(
        SpeakRequest("lounge", long_message.strip()), now=NOON)
    speaker.record_notice(SpeakRequest("lounge", "hi", source="proactive"), now=NOON)
    assert "only just spoke" in speaker.refusal(
        SpeakRequest("lounge", "again"), now=NOON + 5)
    assert speaker.refusal(SpeakRequest("bathroom", "again"), now=NOON + 5) == ""
    assert speaker.refusal(SpeakRequest("lounge", "again"), now=NOON + 11) == ""


# ── the round trip ───────────────────────────────────────────────────────

async def test_speak_sends_keep_command_and_reports_done():
    bus = FakeBus()
    speaker = Speaker(settings())
    note = await speaker.speak(home_with(bus), parse("tell the lounge dinner's ready"),
                               "jack", 2, now=NOON)
    assert note.startswith("Done: said 'dinner's ready' in the lounge")
    assert "Alexa's voice" in note
    (cmd,) = commands(bus)
    assert cmd["action"] == "script.keep_cortana_speak"
    assert cmd["entity_id"] == "script.keep_cortana_speak"
    assert cmd["data"] == {"target": "media_player.lounge_party_time", "text": "dinner's ready",
                           "speak_via": "alexa", "volume": 0.5, "room": "lounge"}


async def test_speak_failure_is_honest():
    bus = FakeBus(answer=False)
    speaker = Speaker(settings())
    note = await speaker.speak(home_with(bus), parse("tell the bathroom bath time"),
                               "jack", 2, now=NOON)
    assert "didn't answer" in note and "NOT said" in note
    assert not note.startswith("Done:")


async def test_speak_unconfirmed_is_said_as_unconfirmed():
    bus = FakeBus(answer=None)
    speaker = Speaker(settings())
    note = await speaker.speak(home_with(bus), parse("tell the lounge dinner's ready"),
                               "jack", 0.2, now=NOON)
    assert "hasn't confirmed" in note and "can't say for sure" in note


async def test_speak_without_script_or_speaker_sends_nothing():
    speaker = Speaker(settings())
    no_script = {**HOUSE, "items": [i for i in HOUSE["items"]
                                    if i["id"] != "script.keep_cortana_speak"]}
    bus = FakeBus()
    note = await speaker.speak(home_with(bus, no_script), parse("tell the lounge hi there"),
                               "jack", 2, now=NOON)
    assert "isn't set up" in note and commands(bus) == []
    # Bedroom speaker is unavailable in the catalog: refused before sending.
    bus = FakeBus()
    note = await speaker.speak(home_with(bus), parse("tell the bedroom goodnight"),
                               "jack", 2, now=NOON)
    assert "didn't answer" in note and commands(bus) == []
    # No Home Assistant at all.
    note = await speaker.speak(None, parse("tell the lounge hi there"), "jack", 2, now=NOON)
    assert "isn't connected" in note


async def test_speak_tool_and_registry():
    bus = FakeBus()
    speaker = Speaker(settings())
    brain = SimpleNamespace(speaker=speaker, home=home_with(bus), settings=settings())
    ctx = ToolContext(brain=brain, session=None, speaker="jack", kind="chat",
                      now=NOON, timezone="Australia/Melbourne")
    tools = {t.name: t for t in registry(ctx)}
    assert "speak" in tools
    assert tools["speak"].args["properties"]["room"]["enum"] == ["", *speak.ROOMS]
    result = await t_speak({"room": "bathroom", "message": "the bath is full"}, ctx)
    assert result.ok and "bathroom" in result.text
    assert result.data["target"] == "media_player.bathroom"
    # Without the script in the catalog the tool is not offered.
    no_script = {**HOUSE, "items": [i for i in HOUSE["items"]
                                    if i["id"] != "script.keep_cortana_speak"]}
    brain.home = home_with(FakeBus(), no_script)
    assert "speak" not in {t.name for t in registry(ctx)}


def test_notice_fields_carry_kind_and_room():
    speaker = Speaker(settings())
    request, refused = speaker.proactive_decision("Dinner is ready.", now=NOON)
    fields = speaker.notice_fields(request, speak=not refused, reason=refused)
    assert fields["speak"] is True
    assert fields["room"] == "lounge" and fields["target"] == "media_player.lounge_party_time"
    assert fields["speak_via"] == "alexa" and fields["volume"] == 0.5
    request, refused = speaker.proactive_decision("Dinner is ready.", now=LATE)
    fields = speaker.notice_fields(request, speak=not refused, reason=refused)
    assert fields["speak"] is False and "outside the hours" in fields["speak_reason"]
