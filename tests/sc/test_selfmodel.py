"""Self-model loop (Phase 7): act -> record -> learn.

Writers on every path (brain rules, typed tools, registry tasks, jobs,
download watcher), privacy scoping, the open-loops store and answer, the
owner-alone earlier-today block and its trim priority, and reflection /
lesson extraction seeing action outcomes without the guards moving.

Real SQLite workspace on a throwaway store; fakes for home/model as in
test_agency.py / test_tasks.py. No Home Assistant, no Radarr, no model.
"""

from __future__ import annotations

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

from sc.brain import Brain
from sc.config import Settings, load_settings
from sc.context import fit
from sc.home import Catalog
from sc.jobs import Clock, Jobs
from sc.mind import Mind, guard_self
from sc.requests import RequestService
from sc.selfmodel import (
    action_summary,
    correction_evidence,
    earlier_today_block,
    parse_follow_up,
    wants_working_on,
    working_on_note,
)
from sc.speak import Speaker
from sc.tasks import Registry
from sc.tools import Tool, ToolContext, run_tool, t_calc, t_task
from sc.workspace import WorkStore

TZ = ZoneInfo("Australia/Melbourne")
NOON = datetime(2026, 12, 17, 12, 0, tzinfo=TZ).timestamp()

HOUSE = {
    "mode": "Home", "modes": ["Home", "Away", "Night"],
    "items": [
        {"id": "script.keep_cortana_speak", "name": "KEEP: Cortana speak", "state": "off"},
        {"id": "script.keep_shopping_add", "name": "KEEP: shopping list add", "state": "off"},
        {"id": "light.lounge_lamp", "name": "Lounge lamp", "area": "Lounge", "state": "off"},
        {"id": "media_player.lounge_party_time", "name": "Party Time", "area": "Lounge",
         "state": "idle"},
    ],
}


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


@pytest.fixture
def work():
    return WorkStore(FakeStore())


def settings(**over):
    return replace(Settings(), task_household=("amy",), **over)


class FakeHome:
    def __init__(self, answer=True):
        self._catalog = Catalog.parse(json.dumps({**HOUSE, "ts": NOON}))
        self.last_catalog = self._catalog
        self.answer = answer
        self.commands = []

    @property
    def catalog(self):
        return self._catalog

    async def run(self, cmd, speaker, timeout_s):
        self.commands.append(cmd)
        return f"Done: {cmd.what}." if self.answer else f"'{cmd.what}' did NOT work."


def make_brain(work, home=None):
    brain = object.__new__(Brain)
    brain.settings = settings()
    brain.home = home if home is not None else FakeHome()
    brain.requests = SimpleNamespace(status=lambda speaker, now=None: SimpleNamespace(
        note="Nothing is downloading right now."))
    brain.media, brain.agency = None, None
    brain.speaker = Speaker(brain.settings)
    brain.tasks = Registry(brain.settings)
    brain.work = work
    brain.clock = lambda: NOON
    return brain


def rows(work, person="jack"):
    return work.recent_actions(person=person, owner="jack", limit=50)


# ── writers: brain rules path ─────────────────────────────────────────────

async def test_brain_house_command_success_and_miss_recorded(work):
    brain = make_brain(work)
    note = await brain._house_command("turn the lounge light on", "jack", "chat")
    assert "Done" in note
    (row,) = rows(work)
    assert (row.actor, row.person, row.entity) == ("rule", "jack", "light.lounge_lamp")
    assert "lounge light on" in row.intent and "Done" in row.result

    note = await brain._house_command("turn the kitchen light on", "jack", "chat")
    assert "Nothing was changed" in note
    miss = rows(work)[0]
    assert miss.actor == "rule" and "Nothing was changed" in miss.result
    assert len(brain.home.commands) == 1  # the miss sent nothing


async def test_brain_speak_and_refusal_recorded_once(work):
    brain = make_brain(work)
    await brain._house_command("tell the lounge dinner's ready", "jack", "chat")
    (row,) = rows(work)  # registry logged it; the brain did not log it again
    assert row.actor == "task" and row.task == "speak"

    note = await brain._house_command("add milk to the shopping list", "guest", "chat")
    assert "household" in note
    refusal = rows(work)[0]
    assert refusal.task == "shopping_add" and "nothing was done" in refusal.result


async def test_test_origin_writes_no_action(work):
    brain = make_brain(work)
    await brain._house_command("turn the lounge light on", "jack", "chat", origin="test")
    assert rows(work) == []


# ── writers: tools and tasks ──────────────────────────────────────────────

def tool_ctx(work, brain=None, speaker="jack", origin="owner"):
    brain = brain or SimpleNamespace(settings=settings(), work=work, home=FakeHome(),
                                     tasks=Registry(settings()), speaker=Speaker(settings()),
                                     requests=None)
    session = SimpleNamespace(participants=(speaker,))
    return ToolContext(brain=brain, session=session, speaker=speaker, kind="chat",
                       now=NOON, timezone="Australia/Melbourne", work=work, origin=origin)


async def test_tool_execution_and_failure_recorded(work):
    ctx = tool_ctx(work)
    calc = Tool("calc", "arithmetic", {}, t_calc, "math")
    res = await run_tool(calc, {"expression": "2+2"}, ctx)
    assert res.ok
    (row,) = rows(work)
    assert (row.actor, row.task) == ("tool", "calc")

    async def boom(args, ctx):
        raise RuntimeError("nope")

    res = await run_tool(Tool("boom", "fails", {}, boom), {}, ctx)
    assert not res.ok
    assert rows(work)[0].task == "boom" and "failed" in rows(work)[0].result


async def test_task_via_tool_logged_once_as_task(work):
    ctx = tool_ctx(work)
    res = await run_tool(Tool("shopping_add", "shopping", {},
                              lambda a, c: t_task("shopping_add", a, c)),
                         {"item": "milk"}, ctx)
    assert res.ok
    (row,) = rows(work)
    assert (row.actor, row.task) == ("task", "shopping_add")


# ── writers: jobs, clock, watcher ─────────────────────────────────────────

async def test_job_outcomes_recorded_and_loop_closed(work):
    jid = work.add_job("research", {"task": "season a pan"}, owner="jack", now=NOON)
    work.add_open_loop("follow_up", "jack", "Look into: season a pan",
                       ref=f"job:{jid}", now=NOON)

    class Harness:
        async def run(self, task, owner, session, kind, history, origin="owner"):
            return SimpleNamespace(steps=[], kinds=(), ended="done", why="")

    class Engine:
        active = None
        queued = 0

        async def complete(self, turn, messages, **kw):
            return json.dumps({"answer": "Heat it, oil it, repeat."})

    brain = SimpleNamespace(engine=Engine(), store=SimpleNamespace())
    jobs = Jobs(settings(), brain, work, Harness(), bus=None)
    result = await jobs.run_once()
    assert "Heat it" in result
    (row,) = rows(work)
    assert (row.actor, row.task, row.person) == ("job", "research", "jack")
    assert work.open_loop_rows(person="jack", owner="jack") == []


async def test_job_failure_recorded(work):
    work.add_job("skill", {"ask": "x", "steps": [{"tool": "a"}, {"tool": "b"}]},
                 owner="jack", now=NOON)

    class Engine:
        active = None
        queued = 0

        async def complete(self, turn, messages, **kw):
            raise ValueError("bad json")

    jobs = Jobs(settings(), SimpleNamespace(engine=Engine()), work, None)
    assert (await jobs.run_once()).startswith("failed:")
    (row,) = rows(work)
    assert row.actor == "job" and row.result.startswith("failed:")


def test_timer_ring_recorded(work):
    work.add_timer("jack", "bins", NOON - 60, now=NOON - 3600)
    clock = Clock(work, None, tz="Australia/Melbourne", clock=lambda: NOON)
    assert clock.ring_due(now=NOON)
    (row,) = rows(work)
    assert (row.actor, row.task) == ("clock", "timer")


def test_watcher_terminal_recorded_and_loop_closed(work):
    wid = work.add_watch(owner="jack", kind="movie", arr_id=7, title="Heat", year=1995,
                         season=None, room="lounge", now=NOON, deadline=NOON + 86400,
                         next_check=NOON)
    assert [loop.kind for loop in work.open_loop_rows()] == ["download"]
    service = RequestService(settings())
    service.attach(work=work)
    watch = work.live_watches("jack")[0]
    text = service._terminal(watch, "ready", "Heat (1995) is ready.", now=NOON + 60)
    assert text and service._terminal(watch, "ready", "again", now=NOON + 120) is None
    (row,) = rows(work)  # exactly one terminal row
    assert (row.actor, row.task, row.entity) == ("watcher", "request_media", f"watch:{wid}")
    assert work.open_loop_rows() == []


# ── privacy ───────────────────────────────────────────────────────────────

def test_actions_privacy_scoping(work):
    work.log_action(actor="rule", person="jack", intent="x", task="house",
                    result="Jack's thing", now=NOON)
    work.log_action(actor="rule", person="amy", intent="y", task="house",
                    result="Amy's thing", now=NOON + 1)
    work.log_action(actor="heartbeat", person="jack", intent="check", task="say",
                    result="Heartbeat said something", now=NOON + 2)
    assert len(rows(work, "jack")) == 3          # owner sees all
    amys = work.recent_actions(person="amy", owner="jack")
    assert [r.result for r in amys] == ["Amy's thing"]
    assert work.recent_actions(person="guest", owner="jack") == []


def test_retention_knob_prunes(work):
    work.log_action(actor="rule", person="jack", result="old", now=NOON - 40 * 86400)
    work.log_action(actor="rule", person="jack", result="new", now=NOON,
                    retention_days=30)
    assert [r.result for r in rows(work)] == ["new"]


def test_retention_config(tmp_path):
    cfg = tmp_path / "sc.toml"
    cfg.write_text("actions_retention_days = 30\n")
    assert load_settings(cfg, env={}).actions_retention_days == 30
    assert Settings().actions_retention_days == 90
    cfg.write_text("actions_retention_days = 0\n")
    with pytest.raises(ValueError):
        load_settings(cfg, env={})


# ── open loops ────────────────────────────────────────────────────────────

def test_open_loops_answer_and_privacy(work):
    wid = work.add_watch(owner="jack", kind="movie", arr_id=1, title="Dune: Part Two",
                         year=2024, season=None, room="lounge", now=NOON,
                         deadline=NOON + 86400, next_check=NOON)
    work.update_watch(wid, state="downloading", progress=0.42,
                      next_check=NOON + 60, last_check=NOON)
    work.add_timer("jack", "bins", NOON + 3600, now=NOON)
    work.add_pending("jack", "request_confirm", {}, "Heat (1995). Add it?",
                     expires=NOON + 300, now=NOON)
    work.add_open_loop("promise", "amy", "the plumber quote", due=NOON + 86400, now=NOON)

    note = working_on_note(work, "jack", owner="jack", tz=TZ, now=NOON)
    assert "Dune: Part Two (2024)" in note and "42%" in note
    assert "bins" in note and "Heat (1995). Add it?" in note
    assert "plumber quote" in note  # owner sees everyone's loops

    amys = working_on_note(work, "amy", owner="jack", tz=TZ, now=NOON)
    assert "plumber quote" in amys and "Dune" not in amys and "bins" not in amys

    assert wants_working_on("what are you working on?")
    assert wants_working_on("anything still downloading?")
    assert not wants_working_on("what are you working on tomorrow at work?")


async def test_follow_up_promise_via_brain(work):
    brain = make_brain(work)
    note = await brain._house_command("remind me about the plumber quote", "jack", "chat")
    assert "follow up" in note
    (loop,) = work.open_loop_rows(person="jack", owner="jack")
    assert loop.kind == "promise" and "plumber quote" in loop.text
    assert rows(work)[0].task == "follow_up"
    # Timed reminders stay with the timer tool; questions promise nothing.
    assert parse_follow_up("remind me about the bins at 6pm") is None
    assert parse_follow_up("remind me about the bins?") is None


def test_heartbeat_open_loops_include_promises_and_confirms(work):
    from sc.agency import Agency

    work.add_open_loop("promise", "jack", "the plumber quote", due=NOON + 3600, now=NOON)
    work.add_pending("jack", "request_confirm", {}, "Heat (1995). Add it?",
                     expires=NOON + 300, now=NOON)
    agency = Agency(settings(), SimpleNamespace(work=work), work=work)
    text = agency._open_loops_text(NOON)
    assert "plumber quote" in text and "Heat (1995). Add it?" in text


# ── earlier today block ───────────────────────────────────────────────────

def test_earlier_today_block_and_trim_priority(work):
    work.log_action(actor="rule", person="jack", task="light.turn_on",
                    result="Done: turn on the Lounge lamp.", now=NOON - 3600)
    work.log_action(actor="tool", person="jack", task="calc",
                    result="2 + 2 = 4", now=NOON - 1800)  # read-only: not shown
    block = earlier_today_block(work, owner="jack", tz=TZ, now=NOON)
    assert block.startswith("## Earlier today you did")
    assert "Lounge lamp" in block and "2 + 2" not in block

    facts = "## Facts that may be relevant\n" + "- a fact. " * 40
    fitted = fit(fixed_chars=200, history=[], context=[block, facts], memories=[],
                 budget_tokens=200)
    assert fitted.context[0] is None       # earlier-today drops first
    assert fitted.context[1] is not None


# ── reflection and lessons see outcomes ───────────────────────────────────

class ScriptedEngine:
    def __init__(self, *outputs):
        self.outputs = list(outputs)
        self.calls = []
        self.active = None
        self.queued = 0

    async def complete(self, turn, messages, **kw):
        self.calls.append(messages)
        out = self.outputs.pop(0)
        return out if isinstance(out, str) else json.dumps(out)


async def test_reflection_sees_actions_guard_holds(work):
    old = "- Keep answers short.\n- Pause, don't turn off."
    new = "\n".join(f"- changed line {i}" for i in range(6))  # way over 3 lines
    engine = ScriptedEngine({"notes": new, "why": "actions said so"})
    facts = SimpleNamespace(
        owner_lines_since=lambda owner, since: [("user", "a"), ("user", "b"),
                                                ("user", "c")],
        block=lambda name: SimpleNamespace(text=old),
        set_block=lambda *a, **kw: pytest.fail("guard must reject"))
    brain = SimpleNamespace(engine=engine, work=work)
    mind = Mind(settings(), facts, brain)
    work.log_action(actor="heartbeat", person="jack", task="off:media_player.tv",
                    result="Acted unprompted: turn off the TV. Done.", now=NOON - 3600)
    assert (await mind.reflect_once(now=NOON)).startswith("kept:")
    prompt = engine.calls[0][1]["content"]
    assert "Your recorded actions today" in prompt and "turn off the TV" in prompt
    # The guard itself is unchanged by action input.
    assert guard_self(old, new, max_chars=700, max_changed=3)[0] is None


async def test_lesson_cites_action_record(work):
    row_id = work.log_action(
        actor="heartbeat", person="jack", task="off:media_player.mami_minutes_tv",
        entity="media_player.mami_minutes_tv",
        result="Acted unprompted: turn off the lounge TV. Done.", now=NOON - 3600)
    evidence = correction_evidence(rows(work), "pause the TV, don't turn it off",
                                   "I turned the TV off.")
    assert evidence and f"#{row_id}" in evidence

    engine = ScriptedEngine({"keep": True,
                             "lesson": "Pause the TV instead of turning it off.",
                             "applies": "late-night TV"})
    saved = {}
    learn = SimpleNamespace(
        corrections=lambda owner, idle_s, now=None: [SimpleNamespace(
            session_id="s", message_id=9, text="pause the TV, don't turn it off",
            before="I turned the TV off.", origin="owner")],
        add_lesson=lambda owner, text, applies, source=None, origin="owner":
            saved.update(text=text, applies=applies) or 1,
        mark_lessons=lambda *a, **kw: None,
        quiet_sessions=lambda **kw: [])
    mind = Mind(settings(), SimpleNamespace(), SimpleNamespace(engine=engine, work=work),
                learn=learn)
    assert (await mind.learn_once(now=NOON))["lessons"] == 1
    assert f"(action #{row_id})" in saved["applies"]
    assert "Recorded action it corrects" in engine.calls[0][1]["content"]


def test_action_summary_is_compact(work):
    for i in range(20):
        work.log_action(actor="tool", person="jack", task="calc", result=f"{i}",
                        now=NOON - i)
    work.log_action(actor="rule", person="jack", task="house",
                    result="Nothing was changed. No light matched.", now=NOON)
    summary = action_summary(rows(work), tz=TZ)
    assert "1 via rule" in summary and "calc" not in summary
    assert len(summary.splitlines()) <= 9
