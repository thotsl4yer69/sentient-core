"""Generic task registry (sc/tasks.py): validation, tier/who enforcement,
migration parity for speak/request/scenes, the first new tasks, and
capabilities generated from the registry.

No Home Assistant, no Radarr: a fake home answers KEEP commands from a
catalog dict, a fake workspace keeps pending actions in RAM, and a fake
request service records what the registry handed it.
"""

from __future__ import annotations

import time
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from sc import tasks as tk
from sc.brain import Brain
from sc.config import Settings
from sc.harness import direct, route
from sc.home import Catalog
from sc.persona import Capabilities
from sc.speak import Speaker
from sc.tasks import Executor, Monitor, Registry, Task, TaskContext
from sc.tools import ToolContext
from sc.tools import registry as tool_registry

TZ = ZoneInfo("Australia/Melbourne")
NOON = datetime(2026, 12, 17, 12, 0, tzinfo=TZ).timestamp()

HOUSE = {
    "mode": "Home",
    "modes": ["Home", "Away", "Night"],
    "items": [
        {"id": "script.keep_cortana_speak", "name": "KEEP: Cortana speak", "state": "off"},
        {"id": "script.keep_movie_mode", "name": "KEEP: Movie mode", "state": "off"},
        {"id": "script.keep_shopping_add", "name": "KEEP: shopping list add", "state": "off"},
        {"id": "script.keep_tapline_routine", "name": "KEEP: Tapline routine", "state": "off"},
        {"id": "media_player.lounge_party_time", "name": "Party Time", "area": "Lounge",
         "state": "idle"},
        {"id": "media_player.bathroom", "name": "Bathroom", "area": "Bathroom", "state": "idle"},
        {"id": "sensor.keep_bins", "name": "KEEP: Bins", "state": "Red bin goes out tonight"},
    ],
}


def settings(**over):
    return replace(Settings(), **over)


class FakeHome:
    def __init__(self, house=HOUSE, answer=True):
        self._catalog = Catalog.parse(__import__("json").dumps({**house, "ts": time.time()}))
        self.answer = answer
        self.commands = []

    @property
    def catalog(self):
        return self._catalog

    async def run(self, cmd, speaker, timeout_s):
        self.commands.append(cmd)
        if self.answer:
            return f"Done: {cmd.what}."
        return f"'{cmd.what}' did NOT work. Home Assistant says: refused"


class FakeWork:
    """pending_actions in RAM, same contract as sc/workspace.py."""

    def __init__(self):
        self.rows = []
        self._next = 1

    def add_pending(self, person, task, args, prompt, *, expires, now=None):
        for row in self.rows:
            if row.person == person and row.resolved is None:
                row.resolved = now
        row = SimpleNamespace(id=self._next, person=person, task=task, args=dict(args),
                              prompt=prompt, created=now, expires=expires, resolved=None)
        self._next += 1
        self.rows.append(row)
        return row.id

    def live_pending(self, person, *, now=None):
        now = time.time() if now is None else now
        live = [r for r in self.rows
                if r.person == person and r.resolved is None and r.expires > now]
        return live[-1] if live else None

    def recently_expired_pending(self, person, *, now=None, within_s=3600.0):
        now = time.time() if now is None else now
        rows = [r for r in self.rows if r.person == person and r.resolved is None
                and now - within_s < r.expires <= now]
        return rows[-1] if rows else None

    def resolve_pending(self, pending_id, resolution, *, now=None):
        for row in self.rows:
            if row.id == pending_id and row.resolved is None:
                row.resolved = now
                return True
        return False


class FakeRequests:
    def __init__(self, configured=True):
        self.configured = configured
        self.started = []

    def configured_any(self):
        return self.configured

    async def start(self, req, speaker, *, now=None):
        self.started.append((req, speaker))
        return SimpleNamespace(ok=True, note=f"Add {req.title}? Say yes.",
                               play_query="")


def ctx(person="jack", *, home=None, work=None, requests=None, source="dictated", **over):
    s = over.pop("settings", settings(task_household=("amy",)))
    return TaskContext(person=person, settings=s, home=home if home is not None else FakeHome(),
                       speaker=Speaker(s), requests=requests, work=work,
                       wait=2.0, now=NOON, source=source, **over)


def reg(**over):
    return Registry(settings(task_household=("amy",), **over))


# ── registry validation ──────────────────────────────────────────────────

def _task(**over):
    base = {"name": "test_task", "description": "do a test thing", "capability": "do test things",
                "args": {"type": "object", "properties": {"thing": {"type": "string"}},
                      "required": ["thing"], "additionalProperties": False},
                "executor": Executor("keep_script", "script.keep_test")}
    return Task(**{**base, **over})


def test_shipped_registry_validates_and_covers_the_phases():
    tk.validate_tasks(tk.TASKS)
    names = {t.name for t in tk.TASKS}
    assert {"speak", "request_media", "house_scene", "shopping_add",
            "bins_reminder", "tapline_routine"} <= names
    by_name = {t.name: t for t in tk.TASKS}
    assert (by_name["speak"].tier, by_name["speak"].who) == ("auto", "anyone")
    assert (by_name["request_media"].tier, by_name["request_media"].who) == ("confirm", "owner")
    assert by_name["request_media"].monitor.kind == "watch"
    assert (by_name["shopping_add"].tier, by_name["shopping_add"].who) == ("auto", "household")
    assert (by_name["tapline_routine"].tier, by_name["tapline_routine"].who) == ("auto", "household")
    assert by_name["shopping_add"].executor == Executor("keep_script", "script.keep_shopping_add")
    assert by_name["tapline_routine"].executor == Executor("keep_script", "script.keep_tapline_routine")


@pytest.mark.parametrize("over", [
    {"tier": "sometimes"},
    {"who": "neighbours"},
    {"notice": "shout"},
    {"executor": Executor("magic", "x")},
    {"executor": Executor("keep_script", "light.kitchen")},
    {"executor": Executor("none")},                       # auto task, no executor
    {"tier": "never"},                                    # never task with an executor
    {"monitor": Monitor("stare")},
    {"room_default": "dungeon"},
    {"capability": ""},
    {"description": ""},
    {"args": {"type": "object", "properties": {}, "required": ["thing"]}},
    {"args": {"type": "object", "properties": {"thing": {"type": "funky"}}}},
    {"args": {"type": "object", "properties": {"thing": {"type": "string", "enum": []}}}},
    {"args": {"type": "object", "properties": {"thing": {"type": "string", "maxLength": 0}}}},
    {"name": "Not Snake"},
])
def test_registry_validation_rejects_bad_records(over):
    with pytest.raises(ValueError):
        tk.validate_tasks((_task(**over),))


def test_registry_validation_rejects_duplicates():
    with pytest.raises(ValueError, match="duplicate task name"):
        tk.validate_tasks((_task(), _task()))
    with pytest.raises(ValueError, match="duplicate task route"):
        tk.validate_tasks((_task(route="x"), _task(name="other_task", route="x")))


def test_unknown_task_names_in_config_are_a_startup_error():
    with pytest.raises(ValueError, match="tasks_disabled"):
        Registry(settings(tasks_disabled=("nope",)))
    with pytest.raises(ValueError, match="tasks_who"):
        Registry(settings(tasks_who=("speak:neighbours",)))
    with pytest.raises(ValueError, match="tasks_who"):
        Registry(settings(tasks_who=("nope:household",)))


def test_check_args():
    task = reg().get("speak")
    assert tk.check_args(task, {"room": "lounge", "message": "hi"}) == ""
    assert "needs a message" in tk.check_args(task, {"room": "lounge"})
    assert "must be one of" in tk.check_args(task, {"room": "dungeon", "message": "hi"})
    assert "isn't an argument" in tk.check_args(task, {"room": "", "message": "hi", "x": 1})
    assert "must be text" in tk.check_args(task, {"room": "", "message": 3})


# ── roles, tier and who enforcement ──────────────────────────────────────

def test_roles_from_config():
    r = reg(task_anyone=("guest",))
    assert r.owner == "jack"
    assert r.role("jack") == "owner"
    assert r.role("amy") == "household"
    assert r.role("guest") == "anyone"
    assert r.role("stranger") == "anyone"     # unlisted token holder = guest
    assert Registry(settings(task_owner="amy")).owner == "amy"
    assert Registry(settings(requests_owner="amy")).owner == "amy"


def test_never_tasks_are_not_offered_or_claimed():
    r = reg()
    offered = {t.name for t in r.offered("jack")}
    assert not ({"unlock_door", "disable_alarm", "delete_media"} & offered)
    can, cannot = r.capability_lines("jack", set(tk.TASK_NAMES))
    assert not any("unlock" in c or "alarm" in c or "delete" in c for c in can + cannot)


async def test_never_task_direct_call_is_refused_and_runs_nothing():
    home = FakeHome()
    outcome = await reg().run("unlock_door", {}, ctx(home=home))
    assert not outcome.ok and "never" in outcome.note and home.commands == []


async def test_who_refusal_household_and_owner():
    home = FakeHome()
    r = reg()
    # A guest may not add to the shopping list or run Tapline routines.
    for name, args in (("shopping_add", {"item": "milk"}),
                       ("tapline_routine", {"routine": "morning"}),
                       ("bins_reminder", {"room": ""})):
        outcome = await r.run(name, args, ctx("guest", home=home))
        assert not outcome.ok and "household" in outcome.note
    # Household may not download; only the owner may.
    outcome = await r.run("request_media",
                          {"title": "Heat", "kind": "movie", "year": 1995, "season": 0,
                           "room": ""},
                          ctx("amy", home=home, requests=FakeRequests()))
    assert not outcome.ok and "Only Jack" in outcome.note
    assert home.commands == []
    # Household and owner both pass the household gate.
    assert (await r.run("shopping_add", {"item": "milk"}, ctx("amy", home=home))).ok
    assert (await r.run("shopping_add", {"item": "eggs"}, ctx("jack", home=home))).ok


async def test_tasks_who_override_tightens_speak():
    r = Registry(settings(task_household=("amy",), tasks_who=("speak:household",)))
    home = FakeHome()
    outcome = await r.run("speak", {"room": "lounge", "message": "hi there"},
                          ctx("guest", home=home))
    assert not outcome.ok and home.commands == []
    assert "speak" not in {t.name for t in r.offered("guest")}
    assert "speak" in {t.name for t in r.offered("amy")}


async def test_disabled_task_honest_refusal_and_not_offered():
    r = reg(tasks_disabled=("tapline_routine",))
    home = FakeHome()
    outcome = await r.run("tapline_routine", {"routine": "morning"}, ctx(home=home))
    assert not outcome.ok and "switched off" in outcome.note and home.commands == []
    assert "tapline_routine" not in {t.name for t in r.offered("jack")}
    # tasks_enabled is an allowlist; disabled still wins.
    r2 = reg(tasks_enabled=("speak", "shopping_add"), tasks_disabled=("shopping_add",))
    assert {t.name for t in r2.offered("jack")} == {"speak"}
    # The Phase 1/2 feature flags still gate their tasks.
    assert not reg(speak=False).enabled(reg().get("speak"))
    assert not reg(requests=False).enabled(reg().get("request_media"))


async def test_confirm_tier_creates_pending_then_yes_runs_it():
    task = _task(tier="confirm", confirm_prompt="Do the test thing with {thing}?")
    house = {**HOUSE, "items": [*HOUSE["items"],
                                {"id": "script.keep_test", "name": "KEEP: test", "state": "off"}]}
    home, work = FakeHome(house), FakeWork()
    r = Registry(settings(), tasks=(task,))
    outcome = await r.run("test_task", {"thing": "milk"}, ctx(home=home, work=work))
    assert outcome.ok and outcome.pending and "Say yes" in outcome.note
    assert home.commands == []                       # nothing ran before the yes
    pending = work.live_pending("jack", now=NOON)
    assert pending.task == "task:test_task" and pending.args == {"thing": "milk"}
    # Another person's yes does not resolve it.
    assert await r.handle_pending_turn("yes", ctx("amy", home=home, work=work)) is None
    assert home.commands == []
    # The asker's yes runs exactly the confirmed args, once.
    outcome = await r.handle_pending_turn("yes", ctx(home=home, work=work))
    assert outcome.ok and len(home.commands) == 1
    assert home.commands[0].entity == "script.keep_test"
    assert work.live_pending("jack", now=NOON) is None


async def test_confirm_tier_no_other_turn_and_expiry():
    task = _task(tier="confirm", confirm_prompt="Do it?")
    r = Registry(settings(), tasks=(task,))
    home, work = FakeHome(), FakeWork()
    await r.run("test_task", {"thing": "x"}, ctx(home=home, work=work))
    outcome = await r.handle_pending_turn("no", ctx(home=home, work=work))
    assert outcome.ok and "cancelled" in outcome.note and home.commands == []
    # Any other turn cancels first, then proceeds (None = carry on).
    await r.run("test_task", {"thing": "x"}, ctx(home=home, work=work))
    assert await r.handle_pending_turn("what's the weather", ctx(home=home, work=work)) is None
    assert work.live_pending("jack", now=NOON) is None
    # A late yes after expiry is told so, and nothing runs.
    await r.run("test_task", {"thing": "x"}, ctx(home=home, work=work))
    late = ctx(home=home, work=work)
    late.now = NOON + 301
    outcome = await r.handle_pending_turn("yes", late)
    assert not outcome.ok and "expired" in outcome.note and home.commands == []
    # No workspace: a confirm task refuses rather than running unconfirmed.
    outcome = await r.run("test_task", {"thing": "x"}, ctx(home=home, work=None))
    assert not outcome.ok and home.commands == []


async def test_pending_turn_leaves_request_pendings_alone():
    work = FakeWork()
    work.add_pending("jack", "request_confirm", {}, "Add Heat?", expires=NOON + 300, now=NOON)
    assert await reg().handle_pending_turn("no", ctx(work=work)) is None
    assert work.live_pending("jack", now=NOON) is not None   # sc/requests.py owns it


# ── migration parity: speak, request_media, house scenes ─────────────────

def test_speak_and_request_still_route():
    assert route("tell the lounge dinner's ready")[0] == "speak"
    assert route("download Dune Part Two")[0] == "request"
    calls = direct("download Dune Part Two", ["request"], None)
    assert calls[0].tool == "request_media" and calls[0].args["title"] == "Dune Part Two"


async def test_speak_through_registry_sends_the_same_command():
    home = FakeHome()
    outcome = await reg().run("speak", {"room": "bathroom", "message": "the bath is full"},
                              ctx(home=home, source="tool"))
    assert outcome.ok and "bathroom" in outcome.note
    cmd = home.commands[0]
    assert cmd.entity == "script.keep_cortana_speak"
    assert cmd.data["target"] == "media_player.bathroom"
    assert cmd.data["text"] == "the bath is full"
    assert outcome.data["target"] == "media_player.bathroom"


async def test_request_through_registry_uses_the_handler_confirm():
    requests = FakeRequests()
    outcome = await reg().run(
        "request_media",
        {"title": "Heat", "kind": "movie", "year": 1995, "season": 0, "room": ""},
        ctx(requests=requests, work=FakeWork()))
    assert outcome.ok and outcome.pending
    req, speaker = requests.started[0]
    assert (req.title, req.kind, req.year, speaker) == ("Heat", "movie", 1995, "jack")


async def test_house_scene_through_registry_and_tool_scripts_refused():
    home = FakeHome()
    r = reg()
    outcome = await r.run("house_scene",
                          {"entity": "script.keep_movie_mode", "name": "Movie mode"},
                          ctx(home=home))
    assert outcome.ok and home.commands[0].action == "script.turn_on"
    # A task script is not a scene, even if asked for by entity id.
    outcome = await r.run("house_scene",
                          {"entity": "script.keep_shopping_add", "name": "shopping"},
                          ctx(home=home))
    assert not outcome.ok and len(home.commands) == 1
    # Disabled: scenes refuse honestly.
    outcome = await reg(tasks_disabled=("house_scene",)).run(
        "house_scene", {"entity": "script.keep_movie_mode", "name": "Movie mode"},
        ctx(home=home))
    assert not outcome.ok and "switched off" in outcome.note


def test_tool_enum_and_schema_come_from_the_registry():
    home = FakeHome()
    brain = SimpleNamespace(speaker=Speaker(settings()), home=home, settings=settings(
        task_household=("amy",)), requests=FakeRequests(), tasks=reg(), work=FakeWork(),
        bus=object())
    ctx_jack = ToolContext(brain=brain, session=None, speaker="jack", kind="chat",
                           now=NOON, timezone="Australia/Melbourne", work=brain.work)
    tools = {t.name: t for t in tool_registry(ctx_jack)}
    for name in ("speak", "request_media", "shopping_add", "bins_reminder", "tapline_routine"):
        assert name in tools, name
        task = reg().get(name)
        assert tools[name].purpose == task.description
        assert tools[name].args is task.args
    assert "house_scene" not in tools and "unlock_door" not in tools
    # A guest is offered speak only (anyone-tier), not household/owner tasks.
    ctx_guest = ToolContext(brain=brain, session=None, speaker="guest", kind="chat",
                            now=NOON, timezone="Australia/Melbourne", work=brain.work)
    guest_tools = {t.name for t in tool_registry(ctx_guest)}
    assert "speak" in guest_tools
    assert not ({"request_media", "shopping_add", "bins_reminder", "tapline_routine"}
                & guest_tools)
    # Without the KEEP script in the catalog the tool is not offered.
    no_shopping = {**HOUSE, "items": [i for i in HOUSE["items"]
                                      if i["id"] != "script.keep_shopping_add"]}
    brain.home = FakeHome(no_shopping)
    assert "shopping_add" not in {t.name for t in tool_registry(ctx_jack)}


async def test_brain_house_command_parity():
    """The rules path in sc/brain.py lands in the same executors as before."""
    home, requests = FakeHome(), FakeRequests()
    brain = object.__new__(Brain)
    brain.settings = settings(task_household=("amy",))
    brain.home, brain.requests, brain.media, brain.agency = home, requests, None, None
    brain.speaker = Speaker(brain.settings)
    brain.tasks = Registry(brain.settings)
    brain.work = FakeWork()
    brain.clock = lambda: NOON
    note = await brain._house_command("tell the lounge dinner's ready", "jack", "chat")
    assert "lounge" in note and home.commands[-1].entity == "script.keep_cortana_speak"
    note = await brain._house_command("download Heat from 1995", "jack", "chat")
    assert "Heat" in note and requests.started[0][0].year == 1995
    note = await brain._house_command("movie mode please", "jack", "chat")
    assert "Movie mode" in note and home.commands[-1].entity == "script.keep_movie_mode"
    note = await brain._house_command("add milk to the shopping list", "amy", "chat")
    assert "milk" in note and home.commands[-1].entity == "script.keep_shopping_add"
    note = await brain._house_command("add milk to the shopping list", "guest", "chat")
    assert "household" in note
    # Test-origin turns cannot run the new tasks.
    note = await brain._house_command("run the morning routine on Tapline", "jack", "chat",
                                      origin="test")
    assert "can't run house tasks" in note


# ── the first new tasks ──────────────────────────────────────────────────

@pytest.mark.parametrize("text,args", [
    ("add milk to the shopping list", {"item": "milk"}),
    ("put oat milk on the shopping list", {"item": "oat milk"}),
    ("add the good cheese to my shopping list please", {"item": "good cheese"}),
    ("shopping list: batteries", {"item": "batteries"}),
])
def test_parse_shopping(text, args):
    assert tk.parse_shopping(text) == args


@pytest.mark.parametrize("text", [
    "what's on the shopping list?",
    "add milk to the list",                    # not clearly the shopping list
    "download Dune Part Two",
])
def test_parse_shopping_misses(text):
    assert tk.parse_shopping(text) is None


@pytest.mark.parametrize("text,args", [
    ("run the morning routine on Tapline", {"routine": "morning"}),
    ("start the tapline routine evening", {"routine": "evening"}),
    ("tapline: run the wind down", {"routine": "wind down"}),
])
def test_parse_tapline(text, args):
    assert tk.parse_tapline(text) == args


def test_parse_bins_and_routes():
    assert tk.parse_bins("remind the house about the bins") == {"room": ""}
    assert tk.parse_bins("bins reminder in the bathroom") == {"room": "bathroom"}
    assert tk.parse_bins("when do the bins go out?") is None
    assert route("add milk to the shopping list")[0] == "shopping"
    assert route("remind the house about the bins")[0] == "bins"
    assert route("run the morning routine on Tapline")[0] == "tapline"
    assert direct("add milk to the shopping list", ["shopping"], None)[0].tool == "shopping_add"
    assert direct("run the morning routine on Tapline", ["tapline"], None)[0].args == \
        {"routine": "morning"}


async def test_shopping_and_tapline_executors():
    home = FakeHome()
    r = reg()
    outcome = await r.run("shopping_add", {"item": "milk"}, ctx("amy", home=home))
    assert outcome.ok
    cmd = home.commands[-1]
    assert (cmd.entity, cmd.data) == ("script.keep_shopping_add",
                                      {"item": "milk", "by": "amy"})
    outcome = await r.run("tapline_routine", {"routine": "morning"}, ctx("amy", home=home))
    assert outcome.ok
    cmd = home.commands[-1]
    assert (cmd.entity, cmd.data["routine"]) == ("script.keep_tapline_routine", "morning")
    # HA refusing is reported, not claimed.
    outcome = await r.run("tapline_routine", {"routine": "secret"},
                          ctx("amy", home=FakeHome(answer=False)))
    assert not outcome.ok and "did NOT work" in outcome.note


async def test_keep_script_absent_is_honest_not_set_up():
    no_scripts = {**HOUSE, "items": [i for i in HOUSE["items"]
                                     if not i["id"].startswith("script.keep_shopping")
                                     and not i["id"].startswith("script.keep_tapline")]}
    home = FakeHome(no_scripts)
    for name, args in (("shopping_add", {"item": "milk"}),
                       ("tapline_routine", {"routine": "morning"})):
        outcome = await reg().run(name, args, ctx(home=home))
        assert not outcome.ok and "isn't set up in Home Assistant yet" in outcome.note
    assert home.commands == []


async def test_bins_reminder_speaks_ha_data_or_refuses_honestly():
    home = FakeHome()
    outcome = await reg().run("bins_reminder", {"room": ""}, ctx(home=home))
    assert outcome.ok
    cmd = home.commands[-1]
    assert cmd.entity == "script.keep_cortana_speak"
    assert cmd.data["text"] == "Red bin goes out tonight."
    assert cmd.data["target"] == "media_player.lounge_party_time"
    # No bins entity in the catalog: she doesn't know, and says nothing.
    no_bins = {**HOUSE, "items": [i for i in HOUSE["items"] if "bin" not in i["id"]]}
    home = FakeHome(no_bins)
    outcome = await reg().run("bins_reminder", {"room": ""}, ctx(home=home))
    assert not outcome.ok and "doesn't publish the bins" in outcome.note
    assert home.commands == []
    # An unavailable bins entity is not data either.
    dead = {**HOUSE, "items": [{**i, "state": "unavailable"} if "bin" in i["id"] else i
                               for i in HOUSE["items"]]}
    outcome = await reg().run("bins_reminder", {"room": ""}, ctx(home=FakeHome(dead)))
    assert not outcome.ok


# ── capabilities generated from the registry ─────────────────────────────

def test_capabilities_only_claim_registered_enabled_available():
    r = reg(tasks_disabled=("tapline_routine",))
    available = tk.available_tasks(ctx(requests=FakeRequests()))
    assert {"speak", "request_media", "shopping_add", "bins_reminder",
            "tapline_routine", "house_scene"} <= available
    can, cannot = r.capability_lines("jack", available)
    joined = "; ".join(can)
    assert "speak a message through the house speakers" in joined
    assert "download movies and TV shows" in joined
    assert "add items to the house shopping list" in joined
    assert "bins reminder" in joined
    assert "Tapline" not in joined                    # disabled: not claimed
    assert any("Tapline" in c for c in cannot)        # ...and honestly cannot
    # Not available (script missing) -> cannot phrase, not a claim.
    can, cannot = reg().capability_lines("jack", {"speak"})
    assert not any("shopping" in c for c in can)
    assert any("shopping list" in c for c in cannot)
    # A guest isn't told about household/owner tasks at all.
    can, cannot = reg().capability_lines("guest", available)
    assert not any("shopping" in c or "download" in c for c in can + cannot)


def test_persona_capabilities_from_registry():
    r = reg(tasks_disabled=("shopping_add",))
    can, cannot = r.capability_lines("jack", {"speak", "shopping_add"})
    text = Capabilities(voice=False, home=True, tasks=tuple(can),
                        tasks_cannot=tuple(cannot)).describe()
    assert "speak a message through the house speakers" in text
    assert "add items to the house shopping list" not in text
    assert "add to the shopping list (that isn't set up" in text


def test_home_describe_respects_disabled_tasks():
    home = FakeHome()
    assert "Movie mode" in home.catalog.items[1].name
    from sc.home import HomeControl

    control = object.__new__(HomeControl)
    control._catalog = home.catalog
    control._catalog.ts = time.time()
    full = control.describe({"speak", "house_scene", "shopping_add", "tapline_routine"})
    assert "Movie mode" in full and "speak a message" in full
    assert "shopping list" in full and "Tapline" in full
    # Tool scripts are never scenes in the describe line.
    assert "shopping list add" not in full
    off = control.describe(set())
    assert "Movie mode" not in off and "speak a message" not in off
    assert "shopping" not in off and "Tapline" not in off
