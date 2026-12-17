"""Heartbeat initiative with trusted actions (sc/agency.py, Phase 4).

No Home Assistant and no model: a fake bus answers like KEEP's automation, a
scripted engine stands in for the model, and the workspace runs on a throwaway
SQLite database so cap/dedupe persistence across a "restart" (a new Agency on
the same store) is the real code path.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sqlite3
import threading
import time
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from sc.agency import (NOTICE_TOPIC, Agency, build_tools, catalog_fresh, explain_actions,
                       trusted_tools, wants_why)
from sc.config import Settings, load_settings
from sc.home import RESULT, Catalog, HomeControl
from sc.speak import Speaker
from sc.workspace import WorkStore

TZ = ZoneInfo("Australia/Melbourne")
NOON = datetime(2026, 12, 17, 12, 0, tzinfo=TZ).timestamp()
LATE = datetime(2026, 12, 17, 22, 30, tzinfo=TZ).timestamp()   # past say hours, inside act hours below

TV = "media_player.mami_minutes_tv"
PAUSE_TV = f"pause:{TV}"


def house(ts=NOON, presence=None):
    return {
        "ts": ts, "mode": "Away", "modes": ["Home", "Away", "Night"],
        "presence": {"jack": "home"} if presence is None else presence,
        "items": [
            {"id": "script.keep_cortana_speak", "name": "KEEP: Cortana speak", "state": "off"},
            {"id": "script.keep_movie_mode", "name": "KEEP: Movie mode", "state": "off"},
            {"id": TV, "name": "mami minutes tv TV", "area": "Lounge", "state": "playing",
             "title": "Bluey"},
            {"id": "media_player.lounge_party_time", "name": "Party Time", "area": "Lounge",
             "state": "idle"},
            {"id": "light.lounge_lamp", "name": "Lounge lamp", "area": "Lounge", "state": "on"},
            {"id": "sensor.keep_bins", "name": "KEEP: Bins", "state": "Red bin goes out tonight"},
            {"id": "sensor.keep_fire", "name": "KEEP: Fire danger",
             "state": "Tomorrow: High, total fire ban"},
        ],
    }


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

    def commands(self):
        return [json.loads(p) for t, p in self.sent if t == "sc/home/cmd"]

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

    def choices(self, index=0):
        schema = self.calls[index]["extra"]["response_format"]["json_schema"]["schema"]
        return schema["properties"]["choice"]["enum"]


class FakeStore:
    """Just enough of MemoryStore for WorkStore: a connection, a lock, a tx, an encoder."""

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


def settings(**over):
    return replace(Settings(), **over)


def make(engine, *, work=None, bus=None, catalog=None, checklist=None, **over):
    s = settings(**over)
    bus = bus or FakeBus()
    home = HomeControl(bus)
    home._on_catalog("sc/home/catalog", json.dumps(catalog or house()).encode())
    work = work if work is not None else WorkStore(FakeStore())
    brain = SimpleNamespace(engine=engine, home=home, senses=None,
                            speaker=Speaker(s), work=work)
    agency = Agency(s, brain, bus=bus, checklist_path=checklist)
    return agency, bus, work


def say(message, why="worth saying"):
    return {"choice": "say", "why": why, "message": message}


# ── trust is per tool id, exactly ─────────────────────────────────────────

def test_trusted_tools_exact_tool_id_only():
    tools = build_tools(Catalog.parse(json.dumps(house())))
    trusted, refused = trusted_tools(tools, (PAUSE_TV,))
    assert [t.id for t in trusted] == [PAUSE_TV]           # not off:/quieter:/resume: on the same TV
    assert refused == []
    # A bare entity id (the old shape) trusts nothing, and neither do mode/scene/on verbs.
    trusted, refused = trusted_tools(
        tools, (TV, "mode:Away", "scene:script.keep_movie_mode", "light_on:light.lounge_lamp",
                "resume:" + TV))
    assert trusted == []
    assert set(refused) == {TV, "mode:Away", "scene:script.keep_movie_mode",
                            "light_on:light.lounge_lamp", "resume:" + TV}
    trusted, _ = trusted_tools(tools, ("light_off:light.lounge_lamp",))
    assert [t.id for t in trusted] == ["light_off:light.lounge_lamp"]


async def test_heartbeat_acts_only_on_the_trusted_tool():
    engine = ScriptedEngine({"choice": PAUSE_TV, "why": "TV playing, nobody home", "message": ""})
    agency, bus, work = make(engine, heartbeat_actions=(PAUSE_TV,))
    assert await agency.heartbeat(NOON) == "acted"
    assert PAUSE_TV in engine.choices()
    assert f"off:{TV}" not in engine.choices()             # trust does not leak to sibling actions
    (cmd,) = bus.commands()
    assert cmd["action"] == "media_player.media_pause" and cmd["entity_id"] == TV
    (notice,) = bus.notices()
    assert notice["kind"] == "heartbeat_action" and notice["owner"] == "jack"
    assert notice["priority"] == "normal" and notice["room"] == "lounge"
    assert notice["speak"] is False                        # trusted actions are quiet
    (row,) = work.recent_actions(person="jack", owner="jack")
    assert row.actor == "heartbeat" and row.task == PAUSE_TV and "nobody home" in row.why


async def test_heartbeat_sibling_and_legacy_entity_trust_nothing():
    # Model tries turn-off when only pause is trusted: not in the enum, nothing runs.
    engine = ScriptedEngine({"choice": f"off:{TV}", "why": "x", "message": ""})
    agency, bus, _ = make(engine, heartbeat_actions=(PAUSE_TV,))
    assert await agency.heartbeat(NOON) == "nothing"
    assert bus.commands() == []
    # Legacy config: a bare entity id no longer grants pause (or anything).
    engine = ScriptedEngine({"choice": PAUSE_TV, "why": "x", "message": ""})
    agency, bus, _ = make(engine, heartbeat_actions=(TV,))
    assert await agency.heartbeat(NOON) == "nothing"
    assert PAUSE_TV not in engine.choices()
    assert bus.commands() == []


async def test_heartbeat_never_acts_twice_on_same_tool_in_a_day():
    engine = ScriptedEngine({"choice": PAUSE_TV, "why": "late", "message": ""},
                            {"choice": PAUSE_TV, "why": "late again", "message": ""})
    agency, bus, _ = make(engine, heartbeat_actions=(PAUSE_TV,))
    assert await agency.heartbeat(NOON) == "acted"
    # Fresh catalog at the second tick, so dedupe (not staleness) is what refuses.
    agency.brain.home._on_catalog("sc/home/catalog",
                                  json.dumps(house(ts=NOON + 1900)).encode())
    assert await agency.heartbeat(NOON + 1900) == "nothing"
    assert PAUSE_TV not in engine.choices(1)
    assert len(bus.commands()) == 1


# ── cap and dedupe survive a restart ──────────────────────────────────────

async def test_cap_and_dedupe_survive_restart():
    work = WorkStore(FakeStore())
    engine = ScriptedEngine(say("The lounge TV is still playing Bluey."))
    agency, bus, _ = make(engine, work=work, heartbeat_max_per_day=2)
    assert await agency.heartbeat_if_due(NOON) == "said"
    assert bus.notices()[0]["speak"] is True               # noon, jack home, speak script present
    assert bus.notices()[0]["kind"] == "heartbeat" and bus.notices()[0]["owner"] == "jack"
    assert bus.notices()[0]["room"] == "lounge"

    # "Restart": a new Agency on the same workspace. Interval, dedupe and cap all hold.
    engine = ScriptedEngine(say("The lounge TV is still playing Bluey."),
                            say("Red bin goes out tonight."))
    agency, bus, _ = make(engine, work=work, heartbeat_max_per_day=2)
    assert await agency.heartbeat_if_due(NOON + 60) == "not due"        # interval persisted
    assert await agency.heartbeat_if_due(NOON + 1900) == "nothing"      # exact repeat deduped
    assert "already said or did today" in engine.prompt()
    assert await agency.heartbeat_if_due(NOON + 3800) == "said"         # second and last today
    engine = ScriptedEngine(say("One more thing."))
    agency, _, _ = make(engine, work=work, heartbeat_max_per_day=2)
    assert await agency.heartbeat_if_due(NOON + 7600) == "not due"      # cap of 2, across restarts
    assert work.heartbeat_state().count == 2


# ── quiet hours, act hours, presence ──────────────────────────────────────

async def test_quiet_hours_say_becomes_notification_only():
    engine = ScriptedEngine(say("Total fire ban tomorrow."))
    agency, bus, _ = make(engine, catalog=house(ts=LATE),
                          heartbeat_active_hours="08:00-23:30",
                          heartbeat_act_hours="08:00-23:30")
    assert await agency.heartbeat_if_due(LATE) == "said"   # tick runs late for acting…
    (notice,) = bus.notices()
    assert notice["speak"] is False                        # …but speech stops at 22:00
    assert "say hours" in notice["speak_reason"] or "outside" in notice["speak_reason"]


async def test_late_night_pause_fires_quietly_inside_act_hours():
    engine = ScriptedEngine({"choice": PAUSE_TV, "why": "playing late, Away", "message": ""})
    agency, bus, _ = make(engine, catalog=house(ts=LATE, presence={"jack": "not_home"}),
                          heartbeat_actions=(PAUSE_TV,),
                          heartbeat_active_hours="08:00-23:30",
                          heartbeat_act_hours="08:00-23:30")
    assert await agency.heartbeat_if_due(LATE) == "acted"
    assert bus.commands()[0]["action"] == "media_player.media_pause"
    assert bus.notices()[0]["speak"] is False


async def test_act_hours_gate_trusted_actions():
    engine = ScriptedEngine({"choice": PAUSE_TV, "why": "x", "message": ""})
    agency, bus, _ = make(engine, heartbeat_actions=(PAUSE_TV,),
                          heartbeat_act_hours="20:00-23:30")
    assert await agency.heartbeat(NOON) == "nothing"       # noon is outside act hours
    assert PAUSE_TV not in engine.choices()
    assert bus.commands() == []


async def test_presence_gate_falls_back_to_notification():
    engine = ScriptedEngine(say("The lounge TV is still playing Bluey."))
    agency, bus, _ = make(engine, catalog=house(presence={"jack": "not_home"}))
    assert await agency.heartbeat(NOON) == "said"
    (notice,) = bus.notices()
    assert notice["speak"] is False
    assert "Nobody's home" in notice["speak_reason"]
    assert "Jack is away" in engine.prompt()                # presence, Phase 6 wording


# ── stale catalog: refuse to act ──────────────────────────────────────────

def test_catalog_freshness_window():
    cat = Catalog.parse(json.dumps(house(ts=NOON)))
    assert catalog_fresh(cat, NOON + 299, 300)
    assert not catalog_fresh(cat, NOON + 301, 300)
    assert not catalog_fresh(None, NOON, 300)
    assert not catalog_fresh(cat, NOON - 3600, 300)        # timestamped far in the future


async def test_stale_catalog_refuses_trusted_action():
    engine = ScriptedEngine({"choice": PAUSE_TV, "why": "late", "message": ""})
    agency, bus, _ = make(engine, catalog=house(ts=NOON - 3600),
                          heartbeat_actions=(PAUSE_TV,))
    assert await agency.heartbeat(NOON) == "nothing"
    assert PAUSE_TV not in engine.choices()                # not even offered
    assert bus.commands() == []
    assert "catalog is stale" in engine.prompt()


# ── open loops, sensors, checklist in the prompt ──────────────────────────

async def test_open_loops_sensors_and_checklist_in_prompt(tmp_path):
    work = WorkStore(FakeStore())
    work.add_timer("jack", "put the bins out", NOON + 1800, now=NOON)
    work.add_watch(owner="jack", kind="movie", arr_id=1, title="Dune: Part Two", year=2024,
                   season=None, room="lounge", now=NOON - 3600, deadline=NOON + 86400,
                   next_check=NOON + 45)
    done = work.add_watch(owner="jack", kind="movie", arr_id=2, title="Heat", year=1995,
                          season=None, room="lounge", now=NOON - 7200, deadline=NOON + 86400,
                          next_check=NOON)
    work.claim_watch_notice(done, state="ready", result="Heat is ready.", now=NOON - 600)
    job = work.add_job("research", {"task": "best bin night"}, owner="jack", now=NOON - 900)
    work.finish_job(job, "Tuesday night.", now=NOON - 300)
    checklist = tmp_path / "heartbeat.md"
    checklist.write_text("- Mention a total fire ban tomorrow.\n")
    engine = ScriptedEngine({"choice": "nothing", "why": "", "message": ""})
    agency, _, _ = make(engine, work=work, checklist=checklist)
    assert await agency.heartbeat(NOON) == "nothing"
    prompt = engine.prompt()
    assert "put the bins out" in prompt                    # due timer
    assert "Dune: Part Two (2024)" in prompt               # running download
    assert "Heat (1995)" in prompt and "already announced" in prompt
    assert "best bin night" in prompt                      # research done
    assert "Red bin goes out tonight" in prompt            # bins fact sensor
    assert "total fire ban" in prompt                      # fire fact sensor
    assert "Jack is home" in prompt                        # presence
    assert "Mention a total fire ban tomorrow" in prompt   # checklist


# ── decide writes the log; "why did you do that?" reads it ────────────────

async def test_decide_logs_and_why_answers_from_the_log():
    engine = ScriptedEngine({"choice": "light_off:light.lounge_lamp", "why": "they are off to bed"})
    agency, bus, work = make(engine)
    # decide reads the live catalog (real clock), unlike the pinned heartbeat ticks.
    agency.brain.home._on_catalog("sc/home/catalog",
                                  json.dumps(house(ts=time.time())).encode())
    note = await agency.decide("I'm off to bed", "jack", 2)
    assert note.startswith("You decided to turn off Lounge lamp")
    assert wants_why("why did you turn off the lamp?")
    assert wants_why("what have you done today?")
    assert wants_why("why did you say that?")
    assert not wants_why("what's the weather like?")
    answer = explain_actions(work, "jack", owner="jack", tz=TZ, now=NOON)
    assert "turn off Lounge lamp" in answer and "off to bed" in answer
    # Another person does not see Jack's actions; an empty log says so plainly.
    other = explain_actions(work, "amy", owner="jack", tz=TZ, now=NOON)
    assert "no record" in other and "Lounge lamp" not in other


def test_heartbeat_settings_validate(tmp_path):
    cfg = tmp_path / "sc.toml"
    cfg.write_text('heartbeat_say_hours = "8am to 10pm"\n')
    with pytest.raises(ValueError, match="heartbeat_say_hours"):
        load_settings(env={"SC_CONFIG": str(cfg)})
    cfg.write_text('heartbeat_catalog_max_age_s = 0\n')
    with pytest.raises(ValueError, match="heartbeat_catalog_max_age_s"):
        load_settings(env={"SC_CONFIG": str(cfg)})
    cfg.write_text('heartbeat_actions = ["pause:media_player.mami_minutes_tv"]\n'
                   'heartbeat_act_hours = "08:00-23:30"\n')
    s = load_settings(env={"SC_CONFIG": str(cfg)})
    assert s.heartbeat_actions == (PAUSE_TV,) and s.heartbeat_act_hours == "08:00-23:30"
    assert Settings().heartbeat_actions == ()              # ships empty: opt-in per action
