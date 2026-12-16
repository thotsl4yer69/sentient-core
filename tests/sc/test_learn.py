"""Learning from use (sc/learn.py): lessons from corrections, episodes, the curator, and how they reach
the prompt and the API. Same stand-ins as test_mind.py: bag-of-words encoder, scripted engine."""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace

import httpx
import pytest

from sc.facts import FactStore
from sc.learn import LearnStore, is_correction, parse_episode, parse_lesson, wants_past
from sc.memory import MemoryStore, Session
from sc.mind import Mind
from sc.turns import TurnPreempted

from .test_mind import BagEncoder, ScriptedEngine, settings

DAY = 86400.0


@pytest.fixture
def stores(tmp_path):
    store = MemoryStore(tmp_path / "sc.db", BagEncoder())
    facts = FactStore(store)
    learn = LearnStore(store)
    yield store, facts, learn
    store.close()


def alone(who="jack", sid="x"):
    return Session(sid, (who,), 0.0, 0.0)


def talk(store, people, lines, *, start=1000.0):
    s = store.open_session(people, idle_s=60, now=start)
    t = start
    for role, speaker, text in lines:
        t += 1.0
        store.log(s, role, speaker, text, now=t)
    return s


@pytest.mark.parametrize("text, hit", [
    ("no, that's wrong, I meant the lounge", True),
    ("don't read me the whole forecast", True),
    ("from now on call me Jack, not sir", True),
    ("that was too long", True),
    ("I told you I hate country music", True),
    ("turn on the lounge lamp", False),
    ("what's the weather tomorrow", False),
    ("thanks, that's great", False),
])
def test_is_correction(text, hit):
    assert is_correction(text) is hit


def test_wants_past():
    assert wants_past("what did we decide about the TV last week?")
    assert wants_past("do you remember the mechanic's name")
    assert not wants_past("turn the TV on")


def test_parsers_reject_anything_unusable():
    assert parse_lesson('{"keep": true, "lesson": "Give only the top of the forecast.", "applies": "weather"}') == (
        "Give only the top of the forecast.", "weather")
    assert parse_lesson('{"keep": false, "lesson": "x", "applies": ""}') is None
    assert parse_lesson('{"keep": true, "lesson": "short", "applies": ""}') is None
    assert parse_lesson("not json") is None and parse_lesson("[1]") is None
    assert parse_episode('{"keep": false, "summary": ""}') == ""
    assert parse_episode('{"keep": true, "summary": "Jack and Cortana set up the TV pairing."}').startswith("Jack")
    assert parse_episode('{"summary": "no keep"}') is None and parse_episode("x") is None


def test_lessons_replace_near_duplicates_keep_pins_and_count_use(stores):
    _, _, learn = stores
    a = learn.add_lesson("jack", "Give only today's high and rain chance.", "weather questions", now=10.0)
    learn.pin_lesson(a)
    b = learn.add_lesson("jack", "Give only today's high and rain chance, nothing else.", "weather questions", now=20.0)
    current = learn.lessons("jack")
    assert [x.id for x in current] == [b] and current[0].pinned  # replaced, pin carried over
    old = next(x for x in learn.lessons("jack", include_retired=True) if x.id == a)
    assert old.text.startswith("Give only")  # the old one is kept, retired
    c = learn.add_lesson("jack", "Call the lounge TV the big TV.", "TV names", now=30.0)
    got = learn.relevant_lessons("jack", "turn on the big TV", k=1, now=40.0)
    assert [x.id for x in got] == [b, c]  # pinned first, then the closest
    assert {x.id: x.uses for x in learn.lessons("jack")}[c] == 1
    assert learn.relevant_lessons("partner", "big TV", k=3) == []  # lessons are per owner


def test_curator_retires_unused_and_caps_but_never_pinned(stores):
    _, _, learn = stores
    old = learn.add_lesson("jack", "Read football scores first.", "sport", now=0.0)
    pinned = learn.add_lesson("jack", "Never use the word sir.", "always", now=0.0)
    learn.pin_lesson(pinned)
    fresh = [learn.add_lesson("jack", f"Lesson number {w} about topic {w}.", w, now=100 * DAY)
             for w in ("alpha", "bravo", "charlie")]
    out = learn.curate("jack", stale_days=60, max_lessons=3, now=100 * DAY)
    assert out == {"retired_unused": 1, "retired_over_limit": 1}
    left = {x.id for x in learn.lessons("jack")}
    assert pinned in left and old not in left and len(left) == 3 and len(left & set(fresh)) == 2
    assert learn.restore_lesson(old, now=100 * DAY) and old in {x.id for x in learn.lessons("jack")}


async def test_learn_once_turns_a_correction_into_a_lesson(tmp_path, stores):
    store, facts, learn = stores
    talk(store, ["jack"], [
        ("user", "jack", "what's the weather tomorrow"),
        ("assistant", "jack", "Tomorrow: 24 degrees, wind 15 km/h north, humidity 40 percent, UV 9, sunset 8:41..."),
        ("user", "jack", "too long, just give me the high and if it'll rain"),
    ])
    talk(store, ["jack", "partner"], [("user", "partner", "don't play country music")], start=1100.0)
    engine = ScriptedEngine(
        {"keep": True, "lesson": "Give only the high and the chance of rain.", "applies": "weather"},
    )
    mind = Mind(settings(tmp_path), facts, SimpleNamespace(engine=engine), learn=learn)
    assert await mind.learn_once(now=5000.0) == {"lessons": 1, "episodes": 0}
    prompt = engine.calls[0]["messages"][1]["content"]
    assert "humidity" in prompt and "too long" in prompt  # what she said, then the correction
    assert engine.calls[0]["turn"].kind == "background"
    assert [x.text for x in learn.lessons("jack")] == ["Give only the high and the chance of rain."]
    assert len(engine.calls) == 1  # the shared session's line is never a lesson; both too short for an episode
    assert await mind.learn_once(now=5000.0) == {"lessons": 0, "episodes": 0}  # all marked
    assert len(engine.calls) == 1

    blocks = mind.prompt_blocks(alone(), "what's the weather on Saturday")
    assert any("Lessons from Jack's corrections" in b and "chance of rain" in b for b in blocks)
    assert not any("Lessons" in b for b in mind.prompt_blocks(Session("y", ("jack", "partner"), 0, 0), "weather"))


async def test_episodes_are_written_found_and_private(tmp_path, stores):
    store, facts, learn = stores
    talk(store, ["jack"], [
        ("user", "jack", "the LG TV wants a pairing code"),
        ("assistant", "jack", "Accept it on the TV with the remote."),
        ("user", "jack", "done, it paired"),
        ("user", "jack", "great, next week we sort out Spotify"),
    ])
    talk(store, ["partner"], [("user", "partner", "a"), ("user", "partner", "b"), ("user", "partner", "c")],
         start=1200.0)
    talk(store, ["jack"], [("user", "jack", "hi")], start=1300.0)  # too short: no episode
    engine = ScriptedEngine(
        {"keep": True, "summary": "Jack paired the LG TV and plans to set up Spotify next week."},
        {"keep": True, "summary": "Partner tested something private."},
    )
    mind = Mind(settings(tmp_path), facts, SimpleNamespace(engine=engine), learn=learn)
    assert (await mind.learn_once(now=5000.0))["episodes"] == 2
    assert "Jack: done, it paired" in engine.calls[0]["messages"][1]["content"]
    assert learn.quiet_sessions(idle_s=60, assistant="Cortana", now=5000.0) == []
    blocks = mind.prompt_blocks(alone(sid="new"), "what did we say about the TV last week?")
    diary = [b for b in blocks if b.startswith("## Earlier conversations")]
    assert diary and "LG TV" in diary[0] and "private" not in diary[0]
    assert not any(b.startswith("## Earlier") for b in mind.prompt_blocks(alone(sid="new"), "turn the TV on"))
    assert [e.summary for e in learn.episodes(alone("partner"))] == ["Partner tested something private."]


async def test_learn_defers_when_preempted_and_parks_after_three(tmp_path, stores):
    store, facts, learn = stores
    talk(store, ["jack"], [("user", "jack", "a"), ("user", "jack", "b"), ("user", "jack", "c")])
    engine = ScriptedEngine(*[TurnPreempted("busy")] * 3)
    mind = Mind(settings(tmp_path), facts, SimpleNamespace(engine=engine), learn=learn)
    for _ in range(3):
        await mind.learn_once(now=5000.0)
    assert len(engine.calls) == 3
    assert learn.quiet_sessions(idle_s=60, assistant="Cortana", now=5000.0) == []


async def test_learning_off_does_nothing(tmp_path, stores):
    store, facts, learn = stores
    talk(store, ["jack"], [("user", "jack", "no, that's wrong"), ("user", "jack", "b"), ("user", "jack", "c")])
    engine = ScriptedEngine()
    mind = Mind(settings(tmp_path, learn=False), facts, SimpleNamespace(engine=engine), learn=learn)
    assert await mind.learn_once(now=5000.0) == {"lessons": 0, "episodes": 0}
    assert await mind.curate_once(now=5000.0) == {}
    assert engine.calls == []


def test_old_builds_still_open_the_database(tmp_path, stores):
    store, _, learn = stores
    learn.add_lesson("jack", "Keep it short.", "always")
    store.close()
    db = sqlite3.connect(tmp_path / "sc.db")
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"lessons", "episodes", "learn_marks", "memories", "facts"} <= tables
    assert db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "1"
    db.close()
    MemoryStore(tmp_path / "sc.db", BagEncoder()).close()  # the older code opens it unchanged


async def test_api_shows_lessons_to_the_owner_only(tmp_path, tokens, fake_llm):
    from sc.api import create_app
    from sc.brain import Brain
    from sc.llm import LLMClient

    raw, store_tokens = tokens
    s = settings(tmp_path)
    store = MemoryStore(s.db_path, BagEncoder())
    facts, learn = FactStore(store), LearnStore(store)
    brain = Brain(s, store, LLMClient(fake_llm.url, "fake"))
    brain.mind = brain.mind_loop = Mind(s, facts, brain, learn=learn)
    lid = learn.add_lesson("jack", "Call the lounge TV the big TV.", "TV names")
    app = create_app(s, brain, store_tokens)
    jack = {"Authorization": f"Bearer {raw['jack']}"}
    partner = {"Authorization": f"Bearer {raw['partner']}"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://sc") as c:
        body = (await c.get("/v1/mind", headers=jack)).json()
        assert [x["text"] for x in body["lessons"]] == ["Call the lounge TV the big TV."]
        assert body["stats"]["lessons_current"] == 1 and body["episodes"] == []
        assert "lessons" not in (await c.get("/v1/mind", headers=partner)).json()
        assert (await c.post(f"/v1/mind/lessons/{lid}/forget", headers=partner)).status_code == 404
        r = await c.post(f"/v1/mind/lessons/{lid}/pin", headers=jack)
        assert r.json() == {"lesson": lid, "action": "pin", "changed": True}
        assert (await c.post(f"/v1/mind/lessons/{lid}/forget", headers=jack)).json()["changed"] is True
        assert (await c.post(f"/v1/mind/lessons/{lid}/restore", headers=jack)).json()["changed"] is True
        assert (await c.post(f"/v1/mind/lessons/{lid}/explode", headers=jack)).status_code == 404
        health = (await c.get("/healthz", headers=jack)).json()
        assert health["mind"]["lessons_current"] == 1
    store.close()
