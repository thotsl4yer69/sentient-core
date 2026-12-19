"""Senses and presence in every turn (Phase 6).

Catalog contract (presence/occupancy/freshness), presence rendering
(home/away/unknown/stale/just-changed), the who's-home answer, senses
change-only compaction, and heartbeat speech routing by occupancy. No Home
Assistant and no model: a fake bus, a scripted engine, pinned clocks.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sqlite3
import threading
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from sc.agency import NOTICE_TOPIC, Agency
from sc.config import Settings, load_settings
from sc.context import tokens
from sc.home import (
    RESULT,
    Catalog,
    HomeControl,
    parse_presence_question,
    render_occupancy,
    render_presence,
    whos_home_answer,
)
from sc.persona import Capabilities, build_messages
from sc.senses import Senses, wants_detail
from sc.speak import Speaker, choose_room
from sc.workspace import WorkStore

TZ = ZoneInfo("Australia/Melbourne")
NOON = datetime(2026, 12, 17, 12, 0, tzinfo=TZ).timestamp()


def house(ts=NOON, presence=None, occupancy=None, items=None):
    data = {
        "ts": ts, "mode": "Home", "modes": ["Home", "Away", "Night"],
        "presence": {"jack": {"state": "home", "entity": "person.jack",
                              "since": NOON - 7200},
                     "amy": {"state": "not_home", "entity": "person.amy",
                             "since": NOON - 3600, "last_seen": NOON - 5400}}
        if presence is None else presence,
        "items": items if items is not None else [
            {"id": "script.keep_cortana_speak", "name": "KEEP: Cortana speak", "state": "off"},
            {"id": "media_player.lounge_party_time", "name": "Party Time",
             "area": "Lounge", "state": "idle"},
            {"id": "media_player.downstairs", "name": "Bedroom",
             "area": "Bedroom", "state": "idle"},
        ],
    }
    if occupancy is not None:
        data["occupancy"] = occupancy
    return data


def catalog(**kw) -> Catalog:
    return Catalog.parse(json.dumps(house(**kw)))


# ── catalog contract ──────────────────────────────────────────────────────

def test_catalog_presence_forms_and_anyone_home():
    cat = catalog()
    assert cat.presence == {"jack": "home", "amy": "not_home"}   # simple map kept
    assert cat.presence_detail["jack"].since == NOON - 7200
    assert cat.presence_detail["amy"].last_seen == NOON - 5400
    assert cat.anyone_home is True
    # Bare strings, zone names and person.* items all count.
    cat = catalog(presence={"jack": "Work"}, items=[
        {"id": "person.amy", "name": "Amy", "state": "home", "since": NOON - 60}])
    assert cat.presence_detail["jack"].home is False             # a zone is away
    assert cat.presence_detail["amy"].home is True
    assert cat.presence_detail["amy"].since == NOON - 60
    # Unknown is not nobody home.
    cat = catalog(presence={"jack": "unknown", "amy": "unavailable"})
    assert cat.anyone_home is None
    cat = catalog(presence={})
    assert cat.anyone_home is None and cat.presence_detail == {}


def test_catalog_occupancy_map_and_sensors():
    cat = catalog(occupancy={"lounge": {"state": "on", "since": NOON - 300},
                             "bedroom": "off", "bathroom": "unknown"})
    assert cat.occupied_rooms == ["lounge"]
    assert cat.occupancy["bedroom"].occupied is False
    assert cat.occupancy["bathroom"].occupied is None
    # Occupancy binary_sensors count; motion sensors do not.
    cat = catalog(occupancy=None, items=[
        {"id": "binary_sensor.lounge_presence", "name": "Lounge presence",
         "area": "Lounge", "state": "on", "device_class": "occupancy"},
        {"id": "binary_sensor.hall_motion", "name": "Hall motion",
         "area": "Hall", "state": "on", "device_class": "motion"},
    ])
    assert cat.occupied_rooms == ["lounge"]
    assert "hall" not in cat.occupancy
    # No sensors published: no occupancy claim at all.
    assert catalog().occupancy == {}
    assert render_occupancy(catalog(), NOON) == ""


# ── presence rendering ────────────────────────────────────────────────────

def test_render_presence_home_away_last_seen():
    line = render_presence(catalog(), NOON)
    assert line.startswith("Home now: ")
    assert "Jack is home" in line
    assert "Amy is away (last seen home 1 hour ago)" in line or \
        "Amy is away (last seen home 90 minutes ago)" in line


def test_render_presence_unknown_not_published_and_stale():
    assert "unknown" in render_presence(None, NOON)
    line = render_presence(catalog(presence={}), NOON)
    assert "doesn't publish presence" in line
    assert "not nobody home" in line
    line = render_presence(catalog(presence={"jack": "unknown"}), NOON)
    assert "presence is unknown" in line
    # Stale catalog: last-known wording with the age, never "now".
    line = render_presence(catalog(ts=NOON - 3600), NOON)
    assert "last known 1 hour ago" in line and "stale" in line
    assert not line.startswith("Home now:")


def test_render_presence_just_changed_is_debounce_friendly():
    cat = catalog(presence={"jack": {"state": "home", "since": NOON - 30},
                            "amy": {"state": "not_home", "since": NOON - 45}})
    line = render_presence(cat, NOON)
    assert "just arrived" in line and "flap" in line
    assert "just left" in line
    # Settled presence does not hedge.
    assert "flap" not in render_presence(catalog(), NOON)


def test_render_occupancy_wording():
    line = render_occupancy(catalog(occupancy={"lounge": "on", "bedroom": "off"}), NOON)
    assert "occupied: lounge" in line and "clear: bedroom" in line
    assert "sitting still" in line


# ── who's home ────────────────────────────────────────────────────────────

def test_parse_presence_question():
    assert parse_presence_question("who's home?") == ""
    assert parse_presence_question("Who is at home") == ""
    assert parse_presence_question("is anyone home?") == ""
    assert parse_presence_question("is Jack home?") == "jack"
    assert parse_presence_question("is amy away?") == "amy"
    assert parse_presence_question("where is Jack?", known={"jack"}) == "jack"
    assert parse_presence_question("where is my phone?", known={"jack"}) is None
    assert parse_presence_question("turn off the lounge lamp") is None
    assert parse_presence_question("who's coming home for dinner?") is None


def test_whos_home_answer():
    answer = whos_home_answer(catalog(), NOON)
    assert "Home: Jack" in answer and "Amy is away" in answer
    assert "Jack is home" in whos_home_answer(catalog(), NOON, name="jack")
    assert "Amy is away" in whos_home_answer(catalog(), NOON, name="amy")
    # Nobody home, unknown person, unpublished, stale: all honest.
    answer = whos_home_answer(catalog(presence={"jack": "not_home"}), NOON)
    assert "Nobody published to me is home" in answer
    answer = whos_home_answer(catalog(), NOON, name="sam")
    assert "don't have presence for Sam" in answer
    answer = whos_home_answer(catalog(presence={}), NOON)
    assert "don't know who's home" in answer and "isn't the same as nobody" in answer
    answer = whos_home_answer(None, NOON)
    assert "don't know who's home" in answer
    answer = whos_home_answer(catalog(ts=NOON - 7200), NOON)
    assert "last known 2 hours ago" in answer and "stale" in answer


def test_presence_in_right_now_and_capabilities():
    session = SimpleNamespace(participants=("jack",))
    messages = build_messages(
        persona="You are Cortana.", assistant_name="Cortana",
        capabilities=Capabilities(voice=False, home=True, presence=True),
        session=session, speaker="jack", kind="chat", memories=[], history=[],
        user_text="hello", timezone="Australia/Melbourne", now=NOON,
        presence="Home now: Jack is home.")
    system = messages[0]["content"]
    assert "## Right now" in system and "Home now: Jack is home." in system
    assert "tell who is home" in system
    # House connected but presence unpublished: she must say she doesn't know.
    caps = Capabilities(voice=False, home=True, presence=False).describe()
    assert "tell who is home (Home Assistant doesn't publish presence" in caps


# ── senses compaction ─────────────────────────────────────────────────────

class Clock:
    def __init__(self, now=NOON):
        self.now = now

    def __call__(self):
        return self.now


def vision(objects):
    return json.dumps({"camera_id": "pi1", "location": "front",
                       "objects": objects}).encode()


def radio(model="FineOffset-WH2", **fields):
    return json.dumps({"model": model, "id": 7, **fields}).encode()


def test_senses_quiet_is_one_line_and_cheap():
    clock = Clock()
    senses = Senses(clock=clock)
    senses.on_vision("sentient/sensor/vision/pi1/detection", vision([]))
    senses.on_radio("rtl_433/x/events", radio(temperature_C=21.5, humidity=40))
    clock.now = NOON + 120
    quiet = senses.describe()
    assert quiet.count("\n") == 0                      # one quiet line
    assert quiet.startswith("Senses: ")
    assert tokens(quiet) < 40                          # near-zero prompt cost
    full = senses.describe(detail=True)
    assert full.count("\n") >= 2
    assert tokens(quiet) < tokens(full)


def test_senses_recent_detection_full_once_then_compact():
    clock = Clock()
    senses = Senses(clock=clock)
    senses.on_vision("sentient/sensor/vision/pi1/detection",
                     vision([{"class": "person", "confidence": 0.9}]))
    first = senses.describe()
    assert first.startswith("## What your senses") and "person" in first
    clock.now = NOON + 30
    senses.on_vision("sentient/sensor/vision/pi1/detection",
                     vision([{"class": "person", "confidence": 0.92}]))
    again = senses.describe()
    assert again.count("\n") == 0 and "still sees 1 person" in again
    # The heartbeat audience gets its own full detail, once.
    assert senses.describe(audience="heartbeat").startswith("## What your senses")
    assert senses.describe(audience="heartbeat").count("\n") == 0
    # A new class is a change: full detail again.
    senses.on_vision("sentient/sensor/vision/pi1/detection",
                     vision([{"class": "person", "confidence": 0.9},
                             {"class": "car", "confidence": 0.8}]))
    assert senses.describe().startswith("## What your senses")


def test_senses_weather_chatter_never_earns_detail_radio_alert_does():
    clock = Clock()
    senses = Senses(clock=clock)
    senses.on_vision("sentient/sensor/vision/pi1/detection", vision([]))
    senses.on_radio("rtl_433/x/events", radio(temperature_C=21.5))
    assert senses.describe().count("\n") == 0
    senses.on_radio("rtl_433/x/events",
                    radio(model="Generic-Remote", cmd="open"))
    full = senses.describe()
    assert full.startswith("## What your senses") and "cmd open" in full
    assert senses.describe().count("\n") == 0          # change-only


def test_senses_asked_detail_and_wants_detail():
    assert wants_detail("what does the camera see?")
    assert wants_detail("anything on the radio?")
    assert wants_detail("what have your sensors picked up?")
    assert not wants_detail("what's the weather like?")
    assert not wants_detail("tell the lounge dinner's ready")
    clock = Clock()
    senses = Senses(clock=clock)
    senses.on_vision("sentient/sensor/vision/pi1/detection", vision([]))
    assert senses.describe(detail=True).startswith("## What your senses")
    assert senses.describe().count("\n") == 0


def test_senses_offline_and_quiet_sources_stay_honest_compact():
    clock = Clock()
    senses = Senses(clock=clock)
    senses.on_radio_status("rtl_433/x/availability", b"offline")
    line = senses.describe()
    assert line.count("\n") == 0 and "offline" in line
    assert "no camera reports" in line


# ── speech routing by occupancy ───────────────────────────────────────────

def test_choose_room_occupancy():
    assert choose_room("lounge", [])[0] == "lounge"            # unknown: default
    assert choose_room("lounge", ["lounge", "bedroom"])[0] == "lounge"
    room, why = choose_room("lounge", ["bedroom"])
    assert room == "bedroom" and "occupied" in why
    # Shared rooms before private ones; unknown room keys ignored.
    assert choose_room("lounge", ["bathroom", "upstairs"])[0] == "upstairs"
    assert choose_room("lounge", ["garage"])[0] == "lounge"


class FakeBus:
    def __init__(self):
        self.handlers = {}
        self.sent = []

    def subscribe(self, topic, handler):
        self.handlers[topic] = handler

    def publish(self, topic, payload, retain=False, qos=1):
        self.sent.append((topic, payload))
        if topic == "sc/home/cmd":
            data = json.loads(payload)
            reply = json.dumps({"id": data["id"], "ok": True, "say": ""}).encode()
            asyncio.get_event_loop().call_later(0, lambda: self.handlers[RESULT](RESULT, reply))
        return True

    def notices(self):
        return [json.loads(p) for t, p in self.sent if t == NOTICE_TOPIC]


class ScriptedEngine:
    def __init__(self, *outputs):
        self.outputs = list(outputs)
        self.calls = []

    async def complete(self, turn, messages, **kw):
        self.calls.append({"turn": turn, "messages": messages, **kw})
        out = self.outputs.pop(0)
        return out if isinstance(out, str) else json.dumps(out)

    def prompt(self, index=0):
        return self.calls[index]["messages"][1]["content"]


class FakeStore:
    def __init__(self):
        self._db = sqlite3.connect(":memory:", check_same_thread=False)
        self._lock = threading.RLock()
        self.encoder = SimpleNamespace(encode=lambda text: np.zeros(384, dtype=np.float32))

    @contextlib.contextmanager
    def _tx(self):
        with self._lock:
            try:
                yield self._db
                self._db.commit()
            except Exception:
                self._db.rollback()
                raise


def make_agency(engine, catalog_data, **over):
    s = replace(Settings(), **over)
    bus = FakeBus()
    home = HomeControl(bus)
    home._on_catalog("sc/home/catalog", json.dumps(catalog_data).encode())
    work = WorkStore(FakeStore())
    brain = SimpleNamespace(engine=engine, home=home, senses=None,
                            speaker=Speaker(s), work=work)
    return Agency(s, brain, bus=bus), bus


def say(message):
    return {"choice": "say", "why": "worth saying", "message": message}


async def test_heartbeat_routes_to_occupied_room():
    engine = ScriptedEngine(say("Red bin goes out tonight."))
    agency, bus = make_agency(
        engine, house(occupancy={"lounge": "off", "bedroom": "on"}))
    assert await agency.heartbeat(NOON) == "said"
    (notice,) = bus.notices()
    assert notice["speak"] is True
    assert notice["room"] == "bedroom"                 # occupied, not default lounge
    assert notice["target"] == "media_player.downstairs"
    assert "occupied" in notice["room_reason"]
    assert notice["presence"] == "home" and notice["owner"] == "jack"
    assert "occupied: bedroom" in engine.prompt()      # heartbeat sees occupancy
    assert "Jack is home" in engine.prompt()


async def test_heartbeat_default_room_without_occupancy():
    engine = ScriptedEngine(say("Red bin goes out tonight."))
    agency, bus = make_agency(engine, house())
    assert await agency.heartbeat(NOON) == "said"
    (notice,) = bus.notices()
    assert notice["room"] == "lounge" and notice["speak"] is True


async def test_heartbeat_stale_catalog_presence_unknown_no_routing():
    # Catalog an hour old: presence last-known in the prompt, unknown for
    # speech (unknown allows), occupancy does not route.
    engine = ScriptedEngine(say("Red bin goes out tonight."))
    agency, bus = make_agency(
        engine, house(ts=NOON - 3600,
                      presence={"jack": "not_home"},
                      occupancy={"bedroom": "on"}))
    assert await agency.heartbeat(NOON) == "said"
    (notice,) = bus.notices()
    assert notice["presence"] == "unknown"
    assert notice["room"] == "lounge"                  # stale occupancy ignored
    assert notice["speak"] is True                     # unknown allows, as Phase 1
    assert "last known" in engine.prompt()


async def test_heartbeat_known_away_still_notification_only():
    engine = ScriptedEngine(say("The lounge TV is still playing."))
    agency, bus = make_agency(
        engine, house(presence={"jack": "not_home", "amy": "not_home"},
                      occupancy={"lounge": "on"}))
    assert await agency.heartbeat(NOON) == "said"
    (notice,) = bus.notices()
    assert notice["speak"] is False and notice["presence"] == "away"


# ── config defaults reviewed, not silently flipped ────────────────────────

def test_presence_config_defaults_and_validation(tmp_path):
    s = Settings()
    assert s.home_control is False and s.senses is False and s.media_tools is False
    assert s.presence_debounce_s == 120.0 and s.presence_stale_s == 300.0
    cfg = tmp_path / "sc.toml"
    cfg.write_text("presence_stale_s = 0\n")
    with pytest.raises(ValueError, match="presence_stale_s"):
        load_settings(env={"SC_CONFIG": str(cfg)})
    cfg.write_text("home_control = true\nsenses = true\nmedia_tools = true\n")
    s = load_settings(env={"SC_CONFIG": str(cfg)})
    assert s.home_control and s.senses and s.media_tools
