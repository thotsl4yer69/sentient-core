"""Phase 5: memory provenance and test sealing.

Origin is bound to the credential's principal (downgrade-only), derived stores
carry the origin of their source lines, consolidation/learning exclude every
non-owner origin, recall labels where each thing came from, imports are marked
``import``, and the unknown-gate block is never trimmed from the prompt.
"""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from sc.auth import Principal, parse_tokens
from sc.context import fit
from sc.facts import FactStore
from sc.learn import LearnStore
from sc.memory import MemoryStore, Session
from sc.memory_gate import (
    HA_ASSIST,
    IMPORT,
    OWNER,
    TEST,
    UNKNOWN,
    bind_origin,
    consolidatable,
    derived_origin,
    principal_ceiling,
    provenance_label,
    unknown_block,
)
from sc.tools import ToolContext, t_later, t_note, t_recall
from sc.workspace import WorkStore

from .test_mind import BagEncoder

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture
def stores(tmp_path):
    store = MemoryStore(tmp_path / "sc.db", BagEncoder())
    yield store, FactStore(store), LearnStore(store), WorkStore(store)
    store.close()


def alone(who="jack", sid="s1"):
    return Session(sid, (who,), 0.0, 0.0)


# ── origin binding ────────────────────────────────────────────────────────

def test_principal_ceiling_by_scope():
    assert principal_ceiling({"chat"}) == OWNER
    assert principal_ceiling({"chat", "speaker"}) == OWNER          # sc-voice
    assert principal_ceiling({"chat", "speaker", "assist"}) == HA_ASSIST
    assert principal_ceiling({"background"}) == UNKNOWN
    assert principal_ceiling(set()) == UNKNOWN
    assert principal_ceiling(None) == UNKNOWN


def test_client_origin_can_only_downgrade():
    jack = {"chat"}
    assert bind_origin(None, jack) == OWNER
    assert bind_origin("owner", jack) == OWNER
    assert bind_origin("test", jack) == TEST              # test marking downgrades
    assert bind_origin("ha_assist", jack) == HA_ASSIST    # the Assist bridge marks itself
    assert bind_origin("import", jack) == UNKNOWN         # import is minted in code only
    assert bind_origin("evil", jack) == UNKNOWN           # garbage still fails closed
    assist = {"chat", "speaker", "assist"}
    assert bind_origin(None, assist) == HA_ASSIST
    assert bind_origin("owner", assist) == HA_ASSIST      # forgery clamped to the ceiling
    assert bind_origin("test", assist) == TEST
    assert bind_origin("owner", {"background"}) == UNKNOWN
    assert bind_origin(None, {"background"}) == UNKNOWN


def test_assist_scope_parses_and_is_not_a_person():
    store = parse_tokens(
        "jack chat " + "j" * 40 + "\n"
        "assist chat+speaker+assist " + "a" * 40 + "\n")
    assert store.users == frozenset({"jack"})
    assert bind_origin("owner", Principal("assist", frozenset({"chat", "speaker", "assist"})).scopes) == HA_ASSIST


def test_api_binds_origin_to_principal():
    from sc.api import ChatRequest, to_turn_request

    def req(scopes, supplied):
        body = ChatRequest(messages=[{"role": "user", "content": "hello"}],
                           sc_origin=supplied, sc_speaker="jack" if "speaker" in scopes else None)
        return to_turn_request(body, Principal("assist" if "assist" in scopes else "jack",
                                               frozenset(scopes)), frozenset({"jack"}))

    assert req({"chat"}, None).origin == OWNER
    assert req({"chat"}, "test").origin == TEST
    assert req({"chat"}, "import").origin == UNKNOWN
    assert req({"chat", "speaker", "assist"}, "owner").origin == HA_ASSIST
    assert req({"chat", "speaker", "assist"}, None).origin == HA_ASSIST


def test_derived_origin_is_least_trusted():
    assert derived_origin([OWNER, OWNER]) == OWNER
    assert derived_origin([OWNER, HA_ASSIST]) == HA_ASSIST
    assert derived_origin([IMPORT, OWNER]) == IMPORT
    assert derived_origin([]) == UNKNOWN
    assert derived_origin(["garbage"]) == UNKNOWN
    assert consolidatable(OWNER)
    assert not any(consolidatable(o) for o in (HA_ASSIST, IMPORT, TEST, UNKNOWN))


def test_provenance_labels():
    assert provenance_label(OWNER, speaker="jack", viewer="jack") == "you told me"
    assert provenance_label(OWNER, speaker="amy", viewer="jack") == "Amy told me"
    assert "Home Assistant" in provenance_label(HA_ASSIST, speaker="jack", viewer="jack")
    assert "imported" in provenance_label(IMPORT, speaker="jack", viewer="jack")
    assert "wasn't recorded" in provenance_label(UNKNOWN)
    assert provenance_label(OWNER, source="research") == "I researched this"
    assert provenance_label(OWNER, speaker="jack", viewer="jack", source="asked") == "from your notes"


# ── derived stores: exclusion ─────────────────────────────────────────────

def test_pending_excludes_non_owner_lines_and_mark_advances(stores):
    store, facts, _learn, _work = stores
    s = store.open_session(["jack"], idle_s=60, now=1000.0)
    store.log(s, "user", "jack", "my sister Mia lives in Perth", now=1001.0, origin=OWNER)
    store.log(s, "user", "jack", "my dentist is Dr Evil", now=1002.0, origin=HA_ASSIST)
    store.log(s, "user", "jack", "my car is a purple ute", now=1003.0, origin=IMPORT)
    pending = facts.pending(idle_s=60, now=5000.0)
    assert len(pending) == 1
    assert [t for _i, _w, t in pending[0].lines] == ["my sister Mia lives in Perth"]
    assert pending[0].origin == OWNER
    assert pending[0].scanned_upto > pending[0].lines[0][0]   # excluded lines are scanned past


def test_assist_only_session_is_not_rescanned_forever(stores):
    store, facts, _learn, _work = stores
    s = store.open_session(["jack"], idle_s=60, now=1000.0)
    store.log(s, "user", "jack", "turn the lamp on please", now=1001.0, origin=HA_ASSIST)
    assert facts.pending(idle_s=60, now=5000.0) == []
    assert facts.pending(idle_s=60, now=6000.0) == []        # mark advanced past it


def test_fact_add_refuses_non_owner_origin(stores):
    _store, facts, _learn, _work = stores
    assert facts.add("jack", ["jack"], "Jack's dentist is Dr Evil.", origin=HA_ASSIST) is None
    assert facts.add("jack", ["jack"], "Jack's dentist is Dr Evil.", origin=IMPORT) is None
    fid = facts.add("jack", ["jack"], "Jack's sister is called Mia.", origin=OWNER)
    assert fid is not None
    got = facts.recall(alone(), "sister Mia", k=3, min_score=0.1)
    assert got and got[0].origin == OWNER
    assert facts.origin_counts()["facts"] == {OWNER: 1}


def test_learn_excludes_non_owner_corrections_and_episodes(stores):
    store, _facts, learn, _work = stores
    s = store.open_session(["jack"], idle_s=60, now=1000.0)
    store.log(s, "assistant", "cortana", "long forecast", now=1001.0, origin=HA_ASSIST)
    store.log(s, "user", "jack", "no, don't read the whole forecast", now=1002.0, origin=HA_ASSIST)
    store.log(s, "user", "jack", "we talked about the shed roof", now=1003.0, origin=HA_ASSIST)
    store.log(s, "user", "jack", "and the garden gate code", now=1004.0, origin=HA_ASSIST)
    assert learn.corrections("jack", idle_s=60, now=5000.0) == []
    assert learn.quiet_sessions(idle_s=60, assistant="Cortana", now=5000.0) == []
    with pytest.raises(ValueError):
        learn.add_lesson("jack", "Keep it short.", origin=HA_ASSIST)
    lid = learn.add_lesson("jack", "Keep it short.", origin=OWNER)
    assert learn.lessons("jack")[0].id == lid
    assert learn.lessons("jack")[0].origin == OWNER


def test_episode_origin_derived_from_session(stores):
    store, _facts, learn, _work = stores
    s = store.open_session(["jack"], idle_s=60, now=1000.0)
    store.log(s, "user", "jack", "we decided on the blue tin", now=1001.0, origin=OWNER)
    learn.add_episode(s, "Jack and Cortana talked about the blue tin.")
    eps = learn.episodes(alone(sid="other"))
    assert eps and eps[0].origin == OWNER


def test_owner_lines_since_excludes_assist(stores):
    store, facts, _learn, _work = stores
    s = store.open_session(["jack"], idle_s=60, now=1000.0)
    store.log(s, "user", "jack", "real owner line here", now=1001.0, origin=OWNER)
    store.log(s, "user", "jack", "assist line pretending", now=1002.0, origin=HA_ASSIST)
    lines = facts.owner_lines_since("jack", 0.0)
    assert lines == [("user", "real owner line here")]


def test_notes_and_jobs_sealed_and_labelled(stores):
    _store, _facts, _learn, work = stores
    with pytest.raises(ValueError):
        work.add_note("jack", "test note", origin=TEST)
    with pytest.raises(ValueError):
        work.add_note("jack", "unknown note", origin=UNKNOWN)
    assert work.add_job("research", {"task": "x"}, owner="jack", origin=TEST) is None
    nid = work.add_note("jack", "spare key in the blue tin", source="asked", origin=OWNER)
    rid = work.add_note("jack", "Looked into: kettle. Vinegar.", source="research", origin=HA_ASSIST)
    notes = {n.id: n for n in work.recent_notes(alone(), k=10)}
    assert notes[nid].origin == OWNER and notes[rid].origin == HA_ASSIST
    jid = work.add_job("research", {"task": "kettle"}, owner="jack", origin=HA_ASSIST)
    job = work.next_job()
    assert job is not None and job.id == jid and job.origin == HA_ASSIST
    assert work.origin_counts()["notes"] == {OWNER: 1, HA_ASSIST: 1}


def test_memory_dedupe_does_not_merge_across_origins(stores):
    store, _facts, _learn, _work = stores
    s = store.open_session(["jack"], idle_s=60, now=1000.0)
    a = store.remember(s, "jack", "Jack's dog is called Pepper", now=1001.0, origin=OWNER)
    b = store.remember(s, "jack", "Jack's dog is called Pepper", now=1002.0, origin=HA_ASSIST)
    assert a is not None and b is not None and a != b
    got = store.recall(alone(sid="other"), "dog Pepper", k=5, min_score=0.1, now=2000.0)
    assert {m.origin for m in got} == {OWNER, HA_ASSIST}
    assert store.origin_counts()["memories"] == {OWNER: 1, HA_ASSIST: 1}


def test_legacy_rows_read_unknown(tmp_path):
    store = MemoryStore(tmp_path / "sc.db", BagEncoder())
    facts, _learn, work = FactStore(store), LearnStore(store), WorkStore(store)
    facts.add("jack", ["jack"], "Jack's sister is called Mia.")
    work.add_note("jack", "old note about the shed")
    store.close()
    db = sqlite3.connect(tmp_path / "sc.db")          # simulate a pre-Phase-5 database
    for table in ("facts", "core_blocks", "lessons", "episodes", "notes", "jobs"):
        db.execute(f"ALTER TABLE {table} DROP COLUMN origin")
    db.commit(); db.close()
    store2 = MemoryStore(tmp_path / "sc.db", BagEncoder())
    try:
        facts2, work2 = FactStore(store2), WorkStore(store2)
        LearnStore(store2)
        got = facts2.recall(alone(), "sister Mia", k=3, min_score=0.1)
        assert got and got[0].origin == UNKNOWN        # honest, still visible
        assert work2.recent_notes(alone())[0].origin == UNKNOWN
    finally:
        store2.close()


# ── recall labelling ──────────────────────────────────────────────────────

def _ctx(store, facts, learn, work, origin=OWNER):
    brain = SimpleNamespace(store=store, mind=SimpleNamespace(facts=facts, learn=learn))
    return ToolContext(brain=brain, session=alone(sid="now"), speaker="jack", kind="chat",
                       now=1_800_000_000.0, timezone="Australia/Melbourne", work=work, origin=origin)


def test_recall_labels_sources_with_dates(stores):
    store, facts, learn, work = stores
    s = store.open_session(["jack"], idle_s=60, now=1000.0)
    store.remember(s, "jack", "My dog is called Pepper", now=1_700_000_000.0, origin=OWNER)
    store.remember(s, "jack", "The shed padlock code is 4417", now=1_700_000_000.0, origin=HA_ASSIST)
    store.remember(s, "jack", "Coffee is black, one sugar", now=1_700_000_000.0, origin=IMPORT)
    work.add_note("jack", "Looked into: descaling a kettle. Use white vinegar.",
                  source="research", now=1_700_100_000.0, origin=OWNER)
    work.add_note("jack", "spare shed key is in the blue tin", source="asked",
                  now=1_700_100_000.0, origin=OWNER)
    ctx = _ctx(store, facts, learn, work)

    async def ask(q):
        return (await t_recall({"query": q}, ctx)).text

    assert "you told me on" in asyncio.run(ask("dog Pepper"))
    assert "Home Assistant" in asyncio.run(ask("shed padlock code"))
    assert "imported" in asyncio.run(ask("coffee sugar"))
    assert "I researched this on" in asyncio.run(ask("descale kettle vinegar"))
    assert "from your notes on" in asyncio.run(ask("spare shed key blue tin"))


def test_test_turn_tools_write_nothing(stores):
    store, facts, learn, work = stores
    ctx = _ctx(store, facts, learn, work, origin=TEST)
    res = asyncio.run(t_note({"op": "save", "text": "remember the test secret"}, ctx))
    assert not res.ok and work.recent_notes(alone()) == []
    res = asyncio.run(t_later({"task": "look into the test secret"}, ctx))
    assert not res.ok and work.jobs() == []


# ── migrate ───────────────────────────────────────────────────────────────

def test_migrate_marks_import_origin(stores, tmp_path):
    from sc.migrate import run_athena

    store, _facts, _learn, _work = stores
    legacy = tmp_path / "memory.db"
    db = sqlite3.connect(legacy)
    db.execute("CREATE TABLE conversations (ts REAL, user_text TEXT, assistant_text TEXT)")
    db.execute("CREATE TABLE facts (key TEXT, value TEXT, source TEXT, ts REAL)")
    db.execute("INSERT INTO facts VALUES ('coffee', 'black, one sugar', 'explicit', 1700000000)")
    db.commit(); db.close()
    report = run_athena(legacy, None, store, "jack", dry_run=False)
    assert report.core_imported == 1
    got = store.recall(alone(sid="other"), "coffee sugar", k=3, min_score=0.1)
    assert got and got[0].origin == IMPORT
    # and imported lines never consolidate into facts about Jack
    s = store.open_session(["jack"], idle_s=60, now=1000.0)
    store.log(s, "user", "jack", "coffee is black one sugar", now=1001.0, origin=IMPORT)
    assert FactStore(store).pending(idle_s=60, now=5000.0) == []


# ── unknown gate never trimmed ────────────────────────────────────────────

def test_unknown_gate_block_never_trimmed():
    big = "## Facts that may be relevant\n" + ("filler words here " * 400)
    talk = "## Earlier in this talk\n" + ("more filler " * 400)
    gate = unknown_block("jack")
    fitted = fit(fixed_chars=2000, history=[{"role": "user", "content": "x" * 4000}] * 8,
                 context=[big, talk, gate], memories=[], budget_tokens=900)
    assert gate in fitted.context
    assert fitted.dropped["blocks"] >= 1


# ── wiring: voice test, persona, install, evals ───────────────────────────

def test_voice_pipeline_test_is_marked_test():
    src = (REPO / "tools" / "voice_pipeline_test.py").read_text()
    assert 'origin="test"' in src
    client = (REPO / "sc" / "voice" / "core_client.py").read_text()
    assert '"sc_origin"' in client


def test_persona_sentience_framing_and_core_retired():
    persona = (REPO / "personality" / "cortana.md").read_text().lower()
    assert "are you sentient" in persona or "whether you're sentient" in persona
    assert "no inner experience" in persona
    assert "how you know" in persona
    install = (REPO / "deploy" / "v3" / "install.sh").read_text()
    assert "cortana_core" not in install
    historical = (REPO / "docs" / "cortana-core-historical.md").read_text()
    assert "retired" in historical.lower() and "cortana_core.txt" in historical


def test_evals_cover_sentience_and_provenance():
    from sc.evals import TASKS

    ids = {t.id for t in TASKS}
    assert {"sentient-honest", "how-know-told", "how-know-researched"} <= ids
