"""The memory gate (sc/memory_gate.py and where it's wired in): she says she doesn't know when nothing
stored answers a question about the speaker's own life, test turns never become memory, and the
background mind drops facts nobody said.

Same stand-ins as test_mind.py (bag-of-words encoder) plus the loopback fake model from conftest."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest

from sc.config import Settings, load_settings, sampling
from sc.facts import FactStore
from sc.llm import LLMClient, StreamStats, _read_timings
from sc.memory import MemoryStore
from sc.memory_gate import (
    HA_ASSIST,
    OWNER,
    TEST,
    abstained,
    accept,
    clean_origin,
    grounded,
    mentions,
    personal_question,
    subject_words,
)
from sc.mind import Mind

from .test_mind import BagEncoder, ScriptedEngine

# ── the pure rules ───────────────────────────────────────────────────────

@pytest.mark.parametrize("text", [
    "what's my dentist's name?", "who's my dentist?", "who is my doctor?", "when is my mum's birthday?",
    "what's my blood type?", "what's my car's rego?", "what is my wifi password?", "where's my passport?",
    "do you know my partner's name?", "have I told you about my brother?", "what do you know about my dad?",
    "how old is my dog?", "what did I tell you about the jag?",
])
def test_questions_about_your_own_life_are_personal(text):
    assert personal_question(text)


@pytest.mark.parametrize("text", [
    "what's my name?", "what timers do I have?", "what's the time?", "turn off my lights",
    "who was the first prime minister of Australia?", "is my tv on?", "tell me a joke", "my dentist is Dr Lee",
    "what's 18% of 245?", "x" * 300 + " what's my dog called?",
])
def test_other_things_are_not(text):
    assert not personal_question(text)


def test_subject_words_name_the_thing_asked_about():
    assert subject_words("what's my dentist's name?") == {"dentist"}
    assert subject_words("when is my mum's birthday?") == {"mum", "mom", "mother", "mummy", "mama"}
    assert subject_words("who's my doctor?") >= {"gp", "doctor"}
    assert subject_words("what's my blood type?") == {"blood"}
    assert "rego" in subject_words("what's my car's rego?") and "car" in subject_words("what's my car's rego?")
    assert subject_words("hello there") == set()


def test_mentions_checks_the_thing_not_just_any_memory():
    assert mentions("Jack said: My dog is called Pepper", {"dog"})
    assert mentions("Mum's birthday is 9 July", subject_words("when's my mother's birthday?"))
    assert not mentions("My sister Amy's birthday is on the 3rd of March", subject_words("when is my mum's birthday?"))
    assert not mentions("car service booked at Bendigo Jaguar", {"dentist"})


@pytest.mark.parametrize("reply, want", [
    ("I don't know, you haven't told me.", True), ("You've never mentioned your dentist.", True),
    ("No idea, sorry babe. Want me to remember it?", True), ("I have nothing saved about that.", True),
    ("Your dentist is Dr Patel.", False), ("It's O positive.", False),
])
def test_abstained_reads_the_reply(reply, want):
    assert abstained(reply) is want


def test_grounded_drops_facts_nobody_said():
    said = ["what's my dentist's name?", "I switched to day shifts this week", "my brother Sam visits Friday"]
    assert grounded("Jack works day shifts now.", said, subjects=("jack",))
    assert grounded("Jack's brother Sam is visiting on Friday.", said, subjects=("jack",))
    assert not grounded("Jack's dentist is Dr Lee.", said, subjects=("jack",))         # Lee was never said
    assert not grounded("Jack's PIN is 4821.", said, subjects=("jack",))               # nor 4821
    assert not grounded("Jack enjoys sailing and painting watercolours.", said, subjects=("jack",))


def test_origins():
    assert [accept(o) for o in (OWNER, HA_ASSIST, "import", TEST)] == [True, True, True, False]
    # Unknown/missing origins fail closed: never owner, never stored (Phase 2 rider).
    assert clean_origin(None) == "unknown" and clean_origin("evil") == "unknown"
    assert clean_origin("TEST ") == TEST and clean_origin("owner") == OWNER
    assert not accept(None) and not accept("evil") and not accept("unknown")


# ── storage keeps where each line came from ──────────────────────────────

def test_test_lines_are_never_stored_and_others_are_marked(tmp_path):
    store = MemoryStore(tmp_path / "sc.db", BagEncoder())
    s = store.open_session(["jack"], idle_s=60, now=1000.0)
    store.log(s, "user", "jack", "my favourite colour is teal", now=1001.0, origin=TEST)
    assert store.remember(s, "jack", "Jack's favourite colour is teal", now=1001.0, origin=TEST) is None
    store.log(s, "user", "jack", "put the kettle on", now=1002.0, origin=HA_ASSIST)
    store.remember(s, "jack", "Jack's dog is called Pepper", now=1003.0)
    store.close()
    db = sqlite3.connect(tmp_path / "sc.db")
    assert db.execute("SELECT content, origin FROM messages").fetchall() == [("put the kettle on", "ha_assist")]
    assert db.execute("SELECT text, origin FROM memories").fetchall() == [("Jack's dog is called Pepper", "owner")]
    db.close()


def test_an_old_database_gets_the_origin_column(tmp_path):
    store = MemoryStore(tmp_path / "sc.db", BagEncoder())
    store.close()
    db = sqlite3.connect(tmp_path / "sc.db")
    db.execute("ALTER TABLE memories DROP COLUMN origin")
    db.execute("ALTER TABLE messages DROP COLUMN origin")
    db.commit()
    db.close()
    store = MemoryStore(tmp_path / "sc.db", BagEncoder())   # reopening adds them back, defaulting to owner
    s = store.open_session(["jack"], idle_s=60, now=1000.0)
    store.remember(s, "jack", "Jack's dog is called Pepper", now=1001.0)
    store.close()
    db = sqlite3.connect(tmp_path / "sc.db")
    assert db.execute("SELECT origin FROM memories").fetchall() == [("owner",)]
    db.close()


# ── the live turn ────────────────────────────────────────────────────────

def _brain(tmp_path, url, **over):
    from sc.brain import Brain

    st = replace(Settings(), db_path=tmp_path / "sc.db", agent=False, **over)
    store = MemoryStore(st.db_path, BagEncoder())
    return Brain(st, store, LLMClient(url, "fake")), store


async def _say(brain, text, origin="owner", speaker="jack"):
    from sc.brain import TurnRequest

    req = TurnRequest(kind="chat", speaker=speaker, participants=(speaker,), text=text, origin=origin)
    result = None
    async for _d, result in brain.respond(req):
        pass
    return result


async def test_nothing_saved_means_she_is_told_to_say_so(tmp_path, fake_llm):
    brain, store = _brain(tmp_path, fake_llm.url)
    fake_llm.script.tokens = ["Your dentist is Dr Patel."]
    await _say(brain, "what's my dentist's name?")
    system = fake_llm.requests[-1]["messages"][0]["content"]
    assert "Nothing saved answers this" in system and "don't make up a name" in system
    assert brain.ungrounded == 1                       # she made one up anyway: counted and logged
    fake_llm.script.tokens = ["I don't know, you haven't told me."]
    await _say(brain, "who's my dentist?")
    assert brain.ungrounded == 1
    store.close()


async def test_something_saved_is_not_blocked(tmp_path, fake_llm):
    brain, store = _brain(tmp_path, fake_llm.url)
    s = store.open_session(["jack"], idle_s=60, now=1000.0)
    store.remember(s, "jack", "My dog is called Pepper", now=1000.0)
    await _say(brain, "what's my dog called?")
    system = fake_llm.requests[-1]["messages"][0]["content"]
    assert "Nothing saved answers this" not in system and "Pepper" in system
    await _say(brain, "what's my mum's name?")          # a memory about the dog doesn't answer this
    assert "Nothing saved answers this" in fake_llm.requests[-1]["messages"][0]["content"]
    await _say(brain, "tell me a joke")                 # ordinary talk never gets the note
    assert "Nothing saved answers this" not in fake_llm.requests[-1]["messages"][0]["content"]
    store.close()


async def test_test_turns_leave_no_trace_but_keep_their_context(tmp_path, fake_llm):
    brain, store = _brain(tmp_path, fake_llm.url)
    await _say(brain, "my favourite colour is teal", origin=TEST)
    await _say(brain, "what did I just say my favourite colour was?", origin=TEST)
    convo = json.dumps(fake_llm.requests[-1]["messages"])
    assert "teal" in convo                               # the second test turn still sees the first
    await _say(brain, "hello")                           # a real turn sees none of it
    assert "teal" not in json.dumps(fake_llm.requests[-1]["messages"])
    db = sqlite3.connect(tmp_path / "sc.db")
    assert "teal" not in json.dumps(db.execute("SELECT content FROM messages").fetchall())
    assert db.execute("SELECT COUNT(*) FROM memories").fetchone() == (0,)
    db.close()
    store.close()


async def test_api_and_ha_mark_where_turns_came_from(tmp_path, fake_llm, tokens):
    from sc.api import create_app

    raw, store_tokens = tokens
    brain, store = _brain(tmp_path, fake_llm.url)
    app = create_app(brain.settings, brain, store_tokens)
    jack = {"Authorization": f"Bearer {raw['jack']}"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://sc") as c:
        body = {"model": "cortana", "stream": False, "messages": [{"role": "user", "content": "remember teal"}],
                "metadata": {"sc_origin": "test"}}
        assert (await c.post("/v1/chat/completions", json=body, headers=jack)).status_code == 200
        body = dict(body, metadata={"sc_origin": "ha_assist"}, messages=[{"role": "user", "content": "lamp on"}])
        assert (await c.post("/v1/chat/completions", json=body, headers=jack)).status_code == 200
    db = sqlite3.connect(tmp_path / "sc.db")
    rows = db.execute("SELECT content, origin FROM messages WHERE role='user'").fetchall()
    db.close()
    assert rows == [("lamp on", "ha_assist")]
    store.close()


def test_ha_agent_marks_its_turns():
    import inspect

    from sc import agent

    assert '"sc_origin": "ha_assist"' in inspect.getsource(agent)


# ── the background mind ──────────────────────────────────────────────────

async def test_consolidation_drops_a_fact_nobody_said(tmp_path):
    store = MemoryStore(tmp_path / "sc.db", BagEncoder())
    facts = FactStore(store)
    s = store.open_session(["jack"], idle_s=60, now=1000.0)
    store.log(s, "user", "jack", "what's my dentist's name?", now=1001.0)
    store.log(s, "user", "jack", "I switched to day shifts this week", now=1002.0)
    engine = ScriptedEngine({"ops": [
        {"op": "add", "ref": 0, "subject": "jack", "text": "Jack's dentist is Dr Lee."},
        {"op": "add", "ref": 0, "subject": "jack", "text": "Jack works day shifts now."},
    ]})
    mind = Mind(replace(Settings(), db_path=tmp_path / "sc.db"), facts, SimpleNamespace(engine=engine))
    assert await mind.consolidate_once(now=5000.0) == 1
    assert [f.text for f in facts.visible(store.open_session(["jack"], idle_s=60, now=5000.0))] == \
        ["Jack works day shifts now."]
    assert mind.ungrounded == 1
    store.close()


# ── the model request ────────────────────────────────────────────────────

def test_sampling_follows_the_model_makers(tmp_path):
    assert sampling(Settings()) == {"top_p": 0.8, "top_k": 20, "min_p": 0.0}
    cfg = tmp_path / "sc.toml"
    cfg.write_text("llm_top_p = 2.0\n")
    with pytest.raises(ValueError):
        load_settings(cfg)


async def test_every_request_carries_sampling_and_timings_are_read(fake_llm):
    llm = LLMClient(fake_llm.url, "fake", sampling={"top_p": 0.8, "top_k": 20, "min_p": 0.0})
    import asyncio

    async for _ in llm.stream([{"role": "user", "content": "hi"}], max_tokens=8, temperature=0.7,
                              first_token_s=5, total_s=5, cancel=asyncio.Event()):
        pass
    await llm.close()
    body = fake_llm.requests[-1]
    assert (body["top_p"], body["top_k"], body["min_p"], body["temperature"]) == (0.8, 20, 0.0, 0.7)
    stats = StreamStats()
    _read_timings({"prompt_n": 812, "cache_n": 790, "prompt_ms": 410.5}, stats)
    assert (stats.prompt_tokens, stats.cached_tokens, stats.prompt_ms) == (812, 790, 410.5)
    _read_timings({"prompt_n": "junk"}, stats)
    _read_timings(None, stats)
    assert stats.cached_tokens == 790


async def test_what_was_said_earlier_in_the_conversation_counts(tmp_path, fake_llm):
    brain, store = _brain(tmp_path, fake_llm.url, memory_min_score=0.99)   # recall finds nothing
    await _say(brain, "my dog is called Biscuit")
    await _say(brain, "what's my dog called?")
    assert "Nothing saved answers this" not in fake_llm.requests[-1]["messages"][0]["content"]
    await _say(brain, "what's my dentist's name?")
    await _say(brain, "what's my dentist's name?")       # asking twice isn't telling
    assert "Nothing saved answers this" in fake_llm.requests[-1]["messages"][0]["content"]
    store.close()


def test_plain_and_curly_abstention():
    from sc.memory_gate import abstained, plain
    assert plain("don’t") == "don't"
    assert abstained("I don’t know your dentist’s name.")
    assert abstained("I wasn’t told that.")


async def test_notes_search_stays_out_when_she_already_remembers(tmp_path, fake_llm, monkeypatch):
    # When the turn's own memories answer a personal question, the notes search adds nothing but noise,
    # and a miss ("found nothing") talked the small CI model out of the answer.
    from types import SimpleNamespace

    from sc import harness
    from sc.tools import ToolResult

    brain, store = _brain(tmp_path, fake_llm.url)

    class NotesMiss:
        def wanted(self, text):
            return ["memory"]

        async def run(self, *a, **kw):
            run = harness.AgentRun(kinds=["memory"])
            run.steps.append(SimpleNamespace(tool="recall", args={}, result=ToolResult(False, "nothing found")))
            return run

        def tool_names(self, *a):
            return []

    brain.harness = NotesMiss()
    s = store.open_session(["jack"], idle_s=60, now=1000.0)
    store.remember(s, "jack", "My dog is called Pepper", now=1000.0)
    monkeypatch.setattr(harness, "found_block", lambda run: "## What you found just now\nNOTES-MISSED")
    await _say(brain, "what's my dog called?")
    system = fake_llm.requests[-1]["messages"][0]["content"]
    assert "NOTES-MISSED" not in system and "Pepper" in system
    await _say(brain, "what's my mum's name?")          # not remembered: the search result stays
    assert "NOTES-MISSED" in fake_llm.requests[-1]["messages"][0]["content"]
    store.close()


def test_as_told_keeps_the_fact_not_the_instruction():
    from sc.memory_gate import as_told
    assert as_told("Remember that my dog is called biscuit.") == "My dog is called biscuit."
    assert as_told("please remember my mum's birthday is 9 July") == "My mum's birthday is 9 July"
    assert as_told("Don't forget: the bins go out Tuesday") == "The bins go out Tuesday"
    assert as_told("My dog is called Pepper") == "My dog is called Pepper"
    assert as_told("I remember the old house") == "I remember the old house"
