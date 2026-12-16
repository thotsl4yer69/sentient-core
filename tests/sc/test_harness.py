"""The agent harness (sc/harness.py, sc/tools.py, sc/workspace.py, sc/context.py, sc/knowledge.py, sc/jobs.py).

Same stand-ins as test_mind.py: a bag-of-words encoder and a scripted engine, so every test is deterministic
and runs without a model. The model's own behaviour is measured on the Orin by ``python -m sc.evals``."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import date, datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from sc.config import Settings
from sc.context import fit, tokens
from sc.harness import AgentRun, Harness, Step, direct, found_block, parse_step, reply_matches, route, step_schema
from sc.jobs import Clock, Jobs
from sc.knowledge import Kiwix, Knowledge, Vault, passages_of
from sc.memory import MemoryStore
from sc.tools import (
    ToolContext,
    ToolResult,
    calculate,
    convert,
    fmt_number,
    parse_clock,
    parse_date,
    parse_duration,
    registry,
    run_tool,
    t_calc,
    t_clock,
    t_convert,
    t_note,
    t_recall,
    t_timer,
)
from sc.turns import TurnPreempted
from sc.workspace import WorkStore

from .test_mind import BagEncoder, ScriptedEngine, keep_with_light

TZ = ZoneInfo("Australia/Melbourne")
LOCAL = datetime(2026, 12, 16, 15, 0, tzinfo=TZ)   # a Wednesday afternoon
NOW = LOCAL.timestamp()


@pytest.fixture
def store(tmp_path):
    s = MemoryStore(tmp_path / "sc.db", BagEncoder())
    yield s
    s.close()


@pytest.fixture
def work(store):
    return WorkStore(store)


def session_for(store, *who):
    return store.open_session(list(who) or ["jack"], idle_s=600, now=NOW)


def brain_for(tmp_path, store, *outputs, home=None, **over):
    st = replace(Settings(), db_path=tmp_path / "sc.db", **over)
    return SimpleNamespace(settings=st, store=store, engine=ScriptedEngine(*outputs), home=home, bus=object(),
                           mind=None, clock=lambda: NOW)


def ctx_for(brain, session, work=None, knowledge=None, kind="chat", speaker="jack"):
    return ToolContext(brain=brain, session=session, speaker=speaker, kind=kind, now=NOW,
                       timezone="Australia/Melbourne", work=work, knowledge=knowledge)


# ── pure helpers ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("expr, want", [
    ("15% of 80", "12"), ("12 * (3+4)", "84"), ("2^10", "1,024"), ("1,250 + 3.5", "1,253.50"),
    ("120 divided by 4 plus 2", "32"), ("sqrt(16)", "4"), ("100 / 3", "33.3333"),
])
def test_calculator(expr, want):
    assert fmt_number(calculate(expr)) == want


@pytest.mark.parametrize("expr", ["__import__('os')", "open('x')", "2 ** 99999999", "a + 1"])
def test_calculator_refuses_anything_but_arithmetic(expr):
    with pytest.raises((ValueError, SyntaxError, OverflowError, TypeError)):
        calculate(expr)


def test_units():
    assert round(convert(10, "km", "mi"), 3) == 6.214
    assert round(convert(100, "f", "c"), 2) == 37.78
    assert convert(2, "cup", "ml") == 500.0
    with pytest.raises(ValueError):
        convert(1, "km", "kg")


@pytest.mark.parametrize("text, want", [
    ("25/12", date(2026, 12, 25)), ("christmas", date(2026, 12, 25)), ("friday", date(2026, 12, 18)),
    ("tomorrow", date(2026, 12, 17)), ("2027-01-11", date(2027, 1, 11)), ("11 January", date(2027, 1, 11)),
    ("Jan 11", date(2027, 1, 11)), ("13/14/2026", None),
])
def test_dates_are_australian(text, want):
    assert parse_date(text, LOCAL.date()) == want


def test_durations_and_clock_times():
    assert parse_duration("10 minutes") == 600
    assert parse_duration("an hour and a half") == 5400
    assert parse_duration("2h 30m") == 9000
    assert parse_duration("half an hour") == 1800
    assert parse_clock("7pm", LOCAL).hour == 19
    assert parse_clock("8 am", LOCAL).day == 17   # already past today: tomorrow


# ── routing and direct calls ─────────────────────────────────────────────

@pytest.mark.parametrize("text, kinds, call", [
    ("what time is it", ["time"], ("clock", {"op": "now"})),
    ("what's 15% of 80", ["math"], ("calc", {"expression": "15% of 80"})),
    ("convert 10 km to miles", ["math"], ("convert", {"value": 10.0, "from": "km", "to": "miles"})),
    ("set a timer for 10 minutes", ["task"], ("timer", {"op": "set", "minutes": 10.0, "label": "timer"})),
    ("remind me at 7pm to call mum", ["task"], ("timer", {"op": "set", "at": "7pm", "label": "call mum"})),
    ("what timers do I have", ["task"], ("timer", {"op": "list"})),
    ("cancel my timers", ["task"], ("timer", {"op": "cancel", "label": "all"})),
    ("what day is 25 december", ["time"], ("clock", {"op": "weekday", "date": "25 december"})),
])
def test_rules_route_and_call_without_the_model(text, kinds, call):
    got = route(text)
    for k in kinds:
        assert k in got
    calls = direct(text, got, LOCAL)
    assert [(c.tool, c.args) for c in calls] == [call]


@pytest.mark.parametrize("text", ["hey how are you", "thanks", "good night", "I had a rough day at work"])
def test_small_talk_skips_the_loop(text):
    assert route(text) == []


@pytest.mark.parametrize("text, call", [
    ("is the tv on", ("house_state", {"what": "tv"})),
    ("what did I say about the car", ("recall", {"query": "what did I say about the car"})),
    ("when is Amy's birthday?", ("recall", {"query": "when is Amy's birthday"})),
    ("look up how often to descale a kettle", ("lookup", {"query": "how often to descale a kettle"})),
    ("split $137.50 four ways", ("calc", {"expression": "137.50 / 4"})),
    ("dinner was $86, tip 15%, what's the total", ("calc", {"expression": "86 * (1 + 15/100)"})),
    ("how many miles is 42 km", ("convert", {"value": 42.0, "from": "km", "to": "miles"})),
    ("what day is it tomorrow", ("clock", {"op": "weekday", "date": "tomorrow"})),
    ("when you get a chance, look into cast iron pans", ("later", {"task": "cast iron pans"})),
])
def test_more_rules(text, call):
    assert [(c.tool, c.args) for c in direct(text, route(text), LOCAL)] == [call]


def test_open_questions_get_no_direct_call():
    for text in ("roughly how long have I got until the holidays", "is it worth descaling or should I buy new"):
        assert direct(text, route(text), LOCAL) == []


# ── tools ────────────────────────────────────────────────────────────────

async def test_clock_tool(tmp_path, store):
    ctx = ctx_for(brain_for(tmp_path, store), session_for(store))
    assert "Wednesday" in (await t_clock({"op": "now"}, ctx)).text
    res = await t_clock({"op": "days_until", "date": "christmas"}, ctx)
    assert res.ok and "9 days away" in res.text
    assert "Friday" in (await t_clock({"op": "weekday", "date": "25/12"}, ctx)).text
    bad = await t_clock({"op": "days_until", "date": "someday"}, ctx)
    assert not bad.ok


async def test_calc_and_convert_tools_report_failure_not_a_guess(tmp_path, store):
    ctx = ctx_for(brain_for(tmp_path, store), session_for(store))
    assert (await t_calc({"expression": "1/0"}, ctx)).ok is False
    assert (await t_convert({"value": 1, "from": "km", "to": "kg"}, ctx)).ok is False
    res = await t_calc({"expression": "18% of 245"}, ctx)
    assert res.ok and res.text.endswith("= 44.1")


async def test_timers_are_private_and_ring_once(tmp_path, store, work):
    brain = brain_for(tmp_path, store)
    jack, amy = session_for(store, "jack"), session_for(store, "amy")
    res = await t_timer({"op": "set", "minutes": 10, "label": "pasta"}, ctx_for(brain, jack, work))
    assert res.ok and "pasta" in res.text
    assert (await t_timer({"op": "list"}, ctx_for(brain, amy, work, speaker="amy"))).text.startswith("No timers")
    assert "pasta" in (await t_timer({"op": "list"}, ctx_for(brain, jack, work))).text

    sent = []
    bus = SimpleNamespace(publish=lambda topic, body, retain=False: sent.append((topic, json.loads(body))))
    clock = Clock(work, bus, tz="Australia/Melbourne")
    assert clock.ring_due(NOW + 300) == []
    said = clock.ring_due(NOW + 601)
    assert said == ["Reminder for Jack: pasta."]
    assert sent[0][0] == "sc/cortana/notice" and sent[0][1]["owner"] == "jack"
    assert clock.ring_due(NOW + 700) == []                       # once only
    assert (await t_timer({"op": "set"}, ctx_for(brain, jack, work))).ok is False


async def test_cancel_by_label(tmp_path, store, work):
    brain = brain_for(tmp_path, store)
    s = session_for(store)
    ctx = ctx_for(brain, s, work)
    await t_timer({"op": "set", "minutes": 5, "label": "tea"}, ctx)
    await t_timer({"op": "set", "minutes": 9, "label": "bins"}, ctx)
    res = await t_timer({"op": "cancel", "label": "tea"}, ctx)
    assert res.ok and "tea" in res.text and "bins" not in res.text
    assert [t.label for t in work.timers(s)] == ["bins"]


async def test_notes_save_find_and_stay_private(tmp_path, store, work):
    brain = brain_for(tmp_path, store)
    jack = session_for(store, "jack")
    await t_note({"op": "save", "text": "the wifi password is on the fridge"}, ctx_for(brain, jack, work))
    found = await t_note({"op": "find", "text": "wifi password"}, ctx_for(brain, jack, work))
    assert found.ok and "fridge" in found.text
    amy = session_for(store, "amy")
    assert not (await t_note({"op": "find", "text": "wifi"}, ctx_for(brain, amy, work, speaker="amy"))).ok


async def test_recall_says_nothing_saved_rather_than_inventing(tmp_path, store, work):
    brain = brain_for(tmp_path, store)
    res = await t_recall({"query": "my dog's name"}, ctx_for(brain, session_for(store), work))
    assert res.ok is False and "nothing saved" in res.text


async def test_run_tool_turns_crashes_and_hangs_into_failures(tmp_path, store):
    from sc.tools import Tool

    ctx = ctx_for(brain_for(tmp_path, store), session_for(store))
    calls = {"n": 0}

    async def flaky(args, c):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom")
        return ToolResult(True, "fine")

    async def hang(args, c):
        await asyncio.sleep(5)

    assert (await run_tool(Tool("f", "", {}, flaky), {}, ctx)).text == "fine"   # one retry on a crash
    res = await run_tool(Tool("h", "", {}, hang), {}, ctx, timeout_s=0.05)
    assert not res.ok and "too long" in res.text


def test_registry_offers_only_what_works(tmp_path, store, work):
    brain = brain_for(tmp_path, store)
    names = [t.name for t in registry(ctx_for(brain, session_for(store)))]
    assert names == ["clock", "calc", "convert", "recall"]
    brain.home = SimpleNamespace(catalog=keep_with_light())
    names = [t.name for t in registry(ctx_for(brain, session_for(store), work, kind="background"))]
    assert {"house_state", "house_do", "timer", "note"} <= set(names)
    assert "later" not in names and "lookup" not in names    # no library, and no jobs from a job


def test_step_schema_is_strict_and_parses(tmp_path, store, work):
    tools = registry(ctx_for(brain_for(tmp_path, store), session_for(store), work))
    schema = step_schema(tools)
    assert schema["additionalProperties"] is False
    assert all(c["additionalProperties"] is False for c in schema["properties"]["call"]["anyOf"])
    assert parse_step('{"thought":"t","call":{"tool":"calc","args":{"expression":"2+2"}}}', tools) == \
        ("calc", {"expression": "2+2"}, "t")
    assert parse_step('{"thought":"t","call":{"tool":"rm","args":{}}}', tools) is None
    assert parse_step("not json", tools) is None


def test_step_schema_compiles_to_a_llama_grammar(tmp_path, store, work):
    grammar = pytest.importorskip("llama_cpp.llama_grammar")
    brain = brain_for(tmp_path, store, home=SimpleNamespace(catalog=keep_with_light()))
    knowledge = SimpleNamespace(available=True)
    tools = registry(ctx_for(brain, session_for(store), work, knowledge))
    gbnf = grammar.json_schema_to_gbnf(json.dumps(step_schema(tools)))
    grammar.LlamaGrammar.from_string(gbnf, verbose=False)


# ── the loop ─────────────────────────────────────────────────────────────

async def test_direct_calls_need_no_model(tmp_path, store, work):
    brain = brain_for(tmp_path, store)
    h = Harness(brain, work=work)
    run = await h.run("what's 15% of 80", "jack", session_for(store), "voice", [])
    assert run.ended == "direct" and run.model_calls == 0
    assert run.steps[0].result.text.endswith("= 12")
    assert brain.engine.calls == []


async def test_loop_plans_acts_and_stops(tmp_path, store, work):
    brain = brain_for(tmp_path, store,
                      {"thought": "check notes", "call": {"tool": "recall", "args": {"query": "car service"}}},
                      {"thought": "enough", "call": {"tool": "answer"}})
    work.add_note("jack", "car service booked for 20 Dec at Bendigo Jaguar", now=NOW - 3600)
    h = Harness(brain, work=work)
    run = await h.run("anything coming up with the jag", "jack", session_for(store), "chat", [], kinds=["memory"])
    assert run.ended == "answer" and run.model_calls == 2
    assert run.tools_used == ["recall", "recall"]                  # the rule's try, then the model's
    assert run.steps[-1].result.ok
    turn = brain.engine.calls[0]["turn"]
    assert turn.kind == "chat"                                     # planned at the person's priority
    assert brain.engine.calls[0]["extra"]["response_format"]["type"] == "json_schema"
    block = found_block(run)
    assert "20 Dec" in block and "Don't mention tools" in block


async def test_loop_stops_on_a_repeat_and_on_the_step_limit(tmp_path, store, work):
    same = {"thought": "again", "call": {"tool": "clock", "args": {"op": "now"}}}
    brain = brain_for(tmp_path, store, same, same)
    run = await Harness(brain, work=work).run("is it the weekend yet or what", "jack", session_for(store),
                                              "chat", [])
    assert run.ended == "repeat" and len(run.steps) == 1

    steps = [{"thought": str(i), "call": {"tool": "calc", "args": {"expression": f"{i}+1"}}} for i in range(9)]
    brain = brain_for(tmp_path, store, *steps, agent_voice_steps=2)
    run = await Harness(brain, work=work).run("split 90 bucks three ways plus tip", "jack", session_for(store),
                                              "voice", [])
    assert run.ended == "limit" and len(run.steps) == 2


async def test_loop_survives_garbage_and_preemption(tmp_path, store, work):
    brain = brain_for(tmp_path, store, "{oops")
    run = await Harness(brain, work=work).run("who is my dentist", "jack", session_for(store), "chat", [])
    assert run.ended == "error" and run.steps[0].tool == "recall"   # the rule's recall ran first
    brain = brain_for(tmp_path, store, TurnPreempted("voice came in"))
    run = await Harness(brain, work=work).run("who is my dentist", "jack", session_for(store), "chat", [])
    assert run.ended == "error" and run.why == "TurnPreempted"


async def test_failed_checks_tell_her_to_say_she_does_not_know(tmp_path, store, work):
    brain = brain_for(tmp_path, store, {"thought": "no tool fits", "call": {"tool": "cannot", "why": "not saved"}})
    run = await Harness(brain, work=work).run("what's my blood type?", "jack", session_for(store), "chat", [])
    assert run.steps[0].tool == "recall" and not run.steps[0].result.ok
    block = found_block(run)
    assert "don't know" in block and "don't invent" in block
    assert run.ended == "direct" and run.model_calls == 0      # recall already looked; no 20 s second search


def test_reply_check_catches_a_wrong_figure():
    run = AgentRun(kinds=["math"], steps=[Step("calc", {"expression": "15% of 80"},
                                               ToolResult(True, "15% of 80 = 12", data={"value": 12.0}))],
                   ended="direct")
    assert reply_matches(run, "That's 12 dollars.") is True
    assert reply_matches(run, "That's about 14.") is False
    assert reply_matches(AgentRun(kinds=[]), "hi") is None


async def test_skills_are_learnt_from_multi_step_wins_and_reused(tmp_path, store, work):
    brain = brain_for(tmp_path, store)
    h = Harness(brain, work=work)
    run = AgentRun(kinds=["time", "math"], ended="answer", steps=[
        Step("clock", {"op": "days_until", "date": "christmas"}, ToolResult(True, "9 days"), by="model"),
        Step("calc", {"expression": "9*24"}, ToolResult(True, "216"), by="model")])
    h.after("how many hours until christmas", run, "jack")
    job = work.next_job()
    assert job.kind == "skill"
    jobs = Jobs(brain.settings, brain, work, h)
    brain.engine.outputs.append({"worth": True, "name": "hours until a date",
                                 "when": "asked how many hours or minutes until a date",
                                 "steps": "clock days_until the date, then calc days times 24"})
    assert (await jobs.run_once()).startswith("skill ")
    skill = work.match_skill("how many hours until new year's eve")
    assert skill is not None and tuple(skill.tools) == ("clock", "calc")


def test_bad_skills_retire_and_duplicates_merge(work):
    a = work.add_skill("hours until", "asked how many hours until a date", "clock then calc", ["clock", "calc"])
    b = work.add_skill("hours until", "asked how many hours until a date", "clock then calc x24",
                       ["clock", "calc"])
    assert [s.id for s in work.skills()] == [b]
    assert a != b
    for _ in range(3):
        work.used_skill(b, False)
    assert work.skills() == []


# ── background jobs ──────────────────────────────────────────────────────

async def test_research_job_saves_a_note_and_sends_a_notice(tmp_path, store, work):
    sent = []
    bus = SimpleNamespace(publish=lambda topic, body, retain=False: sent.append(json.loads(body)))
    brain = brain_for(tmp_path, store, {"thought": "nothing to check", "call": {"tool": "answer"}},
                      {"answer": "Use white vinegar and water, then rinse twice."})
    h = Harness(brain, work=work)
    work.add_job("research", {"task": "how to descale a kettle", "participants": ["jack"]}, owner="jack")
    jobs = Jobs(brain.settings, brain, work, h, bus=bus)
    assert "vinegar" in await jobs.run_once()
    assert "vinegar" in work.find_notes(session_for(store), "kettle")[0].text
    assert sent and sent[0]["kind"] == "research"


async def test_jobs_wait_while_she_is_busy_and_retry_after_preemption(tmp_path, store, work):
    brain = brain_for(tmp_path, store, TurnPreempted("voice"))
    jobs = Jobs(brain.settings, brain, work, Harness(brain, work=work))
    work.add_job("skill", {"ask": "x", "steps": [{"tool": "clock"}, {"tool": "calc"}]})
    brain.engine.active = object()
    assert await jobs.run_once() == "busy"
    brain.engine.active = None
    assert (await jobs.run_once()).startswith("put back")
    assert work.next_job() is not None


async def test_summaries_fold_old_talk(tmp_path, store, work):
    brain = brain_for(tmp_path, store, {"summary": "Jack planned the car service and asked about Christmas."},
                      history_turns=2)
    s = session_for(store)
    for i in range(10):
        store.log(s, "user", "jack", f"line {i}", now=NOW + i)
        store.log(s, "assistant", "cortana", f"reply {i}", now=NOW + i + 0.5)
    jobs = Jobs(brain.settings, brain, work, None)
    assert jobs.queue_summaries(now=NOW + 20) == 1
    assert jobs.queue_summaries(now=NOW + 20) == 0                # no duplicate while queued
    assert (await jobs.run_once()).startswith("summary for")
    upto, text = work.summary(s.id)
    assert "car service" in text and upto > 0


# ── context budget ───────────────────────────────────────────────────────

def test_fit_drops_oldest_and_least_useful_first():
    history = [{"role": "user", "content": "x" * 700}, {"role": "assistant", "content": "y" * 700}] * 6
    blocks = ["## The house\nlamp on", "## Earlier conversations\n" + "z" * 3000, "## What you found just now\nok",
              "## Facts that may be relevant\n" + "f" * 1500]
    out = fit(fixed_chars=2000, history=history, context=blocks, memories=[], budget_tokens=2000)
    kept = [b for b in out.context if b]
    assert "## The house\nlamp on" in kept and "## What you found just now\nok" in kept
    assert not any(b.startswith("## Earlier conversations") for b in kept)
    assert len(out.history) >= 4                                    # the last two turns stay
    total = 2000 / 3.5 + sum(tokens(m["content"]) for m in out.history) + sum(tokens(b) for b in kept)
    assert total <= 2000


def test_fit_leaves_a_small_prompt_alone():
    out = fit(fixed_chars=100, history=[{"role": "user", "content": "hi"}], context=["## The house\nx"],
              memories=[], budget_tokens=3000)
    assert not any(out.dropped.values())


# ── offline library ──────────────────────────────────────────────────────

def test_vault_indexes_searches_and_notices_deletions(tmp_path):
    docs = tmp_path / "vault"
    docs.mkdir()
    (docs / "kettle.md").write_text("# Descaling\nFill the kettle with equal parts white vinegar and water.")
    (docs / "orin.txt").write_text("The Jetson Orin Nano has 8 GB of shared memory.")
    (docs / "skip.bin").write_bytes(b"\x00\x01")
    v = Vault(tmp_path / "k.db", (docs,))
    done = v.index_some()
    assert done["indexed"] == 2 and v.count() >= 2
    hit = v.search("how much memory does the orin have")
    assert hit and "8 GB" in hit[0].text and hit[0].source.startswith("vault")
    (docs / "orin.txt").unlink()
    assert v.index_some()["removed"] == 1
    assert not v.search("orin memory")
    v.close()


def test_folder_taken_out_of_the_library_is_dropped_on_start(tmp_path):
    lib, vault = tmp_path / "library", tmp_path / "blackbox" / "vault"
    lib.mkdir()
    vault.mkdir(parents=True)
    (lib / "kettle.md").write_text("Fill the kettle with equal parts white vinegar and water.")
    (vault / "secret.md").write_text("The blackbox vault holds the lighthouse frequency list.")
    v = Vault(tmp_path / "k.db", (lib, vault))
    v.index_some()
    assert v.search("lighthouse frequency list")
    v.close()
    # restarted with only the library: the vault's passages are gone before any indexing runs
    v = Vault(tmp_path / "k.db", (lib,))
    assert not v.search("lighthouse frequency list")
    assert v.search("kettle vinegar water")
    assert v.count() == 1
    v.close()


def test_library_degrades_cleanly_when_nothing_is_there(tmp_path):
    st = replace(Settings(), db_path=tmp_path / "sc.db", knowledge_dirs=(), kiwix_url="")
    kn = Knowledge.from_settings(st)
    assert kn.available is False
    missing = replace(st, knowledge_dirs=(str(tmp_path / "nope"),))
    assert Knowledge.from_settings(missing).available is False
    down = Kiwix("http://127.0.0.1:9")                               # nothing listens there
    assert down.search("anything") == []


def test_kiwix_results_parse():
    page = ('<div class="results"><ul><li><a href="/content/wikipedia_en/A/Kettle">Kettle</a>'
            '<cite>A kettle is a vessel for boiling water.</cite></li></ul></div>')
    assert Kiwix.parse_results(page)[0] == ("/content/wikipedia_en/A/Kettle", "Kettle",
                                            "A kettle is a vessel for boiling water.")


def test_passages_split_on_paragraphs():
    text = "\n\n".join(f"Paragraph {i} " + "word " * 80 for i in range(6))
    parts = passages_of(text, size=600)
    assert len(parts) > 2 and all(len(p) <= 700 for p in parts)


# ── through Brain and the API ────────────────────────────────────────────

async def test_chat_turn_uses_the_harness_end_to_end(tmp_path, tokens, fake_llm):
    import httpx

    from sc.api import create_app
    from sc.brain import Brain
    from sc.llm import LLMClient

    raw, store_tokens = tokens
    s = replace(Settings(), db_path=tmp_path / "sc.db")
    store = MemoryStore(s.db_path, BagEncoder())
    brain = Brain(s, store, LLMClient(fake_llm.url, "fake"))
    brain.clock = lambda: NOW
    brain.bus = SimpleNamespace(publish=lambda *a, **k: True)
    work = WorkStore(store)
    brain.work, brain.harness = work, Harness(brain, work=work)
    fake_llm.script.tokens = ["Twelve", " bucks."]
    app = create_app(s, brain, store_tokens)
    jack = {"Authorization": f"Bearer {raw['jack']}"}
    partner = {"Authorization": f"Bearer {raw['partner']}"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://sc") as c:
        r = await c.post("/v1/chat/completions", headers=jack,
                         json={"messages": [{"role": "user", "content": "what's 15% of 80?"}]})
        assert r.status_code == 200
        system = fake_llm.requests[-1]["messages"][0]["content"]
        assert "## What you found just now" in system and "= 12" in system
        assert "do exact arithmetic" in system                       # she knows what she can do
        assert len(fake_llm.requests) == 1                           # the rule did it: one model call

        r = await c.post("/v1/chat/completions", headers=jack,
                         json={"messages": [{"role": "user", "content": "set a timer for 10 minutes for the tea"}]})
        assert r.status_code == 200
        body = (await c.get("/v1/work", headers=jack)).json()
        assert [t["label"] for t in body["timers"]] == ["the tea"]
        assert body["skills"] == [] and "jobs" in body
        other = (await c.get("/v1/work", headers=partner)).json()
        assert other["timers"] == [] and "skills" not in other
        health = (await c.get("/healthz", headers=jack)).json()
        assert health["harness"]["work"]["timers"] == 1
    assert store.stats()["memories"] == 0       # a sum and a timer aren't facts about Jack
    store.close()


def test_found_block_clock_and_later_notes():
    from types import SimpleNamespace

    from sc.harness import AgentRun, found_block
    from sc.tools import ToolResult
    run = AgentRun(kinds=["time"])
    run.steps.append(SimpleNamespace(tool="clock", args={}, result=ToolResult(True, "Friday 25 December 2026 is 9 days away.",
                                                                          data={"days": 9})))
    text = found_block(run)
    assert "9 days away" in text and "don't count days yourself" in text and "Say 9, and no other" in text
    run = AgentRun(kinds=["task"])
    run.steps.append(SimpleNamespace(tool="later", args={}, result=ToolResult(True, "Started on it in the background.")))
    assert "get back to them" in found_block(run)


def test_found_block_timer_confirmation_names_what_and_when():
    from types import SimpleNamespace

    from sc.harness import AgentRun, found_block
    from sc.tools import ToolResult
    run = AgentRun(kinds=["task"])
    run.steps.append(SimpleNamespace(tool="timer", args={}, result=ToolResult(True, "Set 'bins' for 7 PM (in 4 hours).")))
    assert "what it's for and when" in found_block(run)
