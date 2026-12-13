"""Legacy Redis -> SQLite import, against a real redis-server."""

from __future__ import annotations

import json
import shutil
import socket
import subprocess
import time

import pytest

from sc.memory import MemoryStore
from sc.migrate import run


@pytest.fixture
def redis_client(tmp_path):
    redis = pytest.importorskip("redis")
    if shutil.which("redis-server") is None:
        pytest.skip("redis-server not installed")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    proc = subprocess.Popen(["redis-server", "--port", str(port), "--save", "", "--dir", str(tmp_path)],
                            stdout=subprocess.DEVNULL)
    client = redis.Redis(port=port)
    for _ in range(50):
        try:
            client.ping()
            break
        except redis.ConnectionError:
            time.sleep(0.1)
    yield client
    proc.terminate()
    proc.wait(5)


def legacy_episode(client, mid, user_msg, assistant_msg, ts):
    """Exactly how sentient/services/memory/engine.py _store_episodic writes."""
    interaction = {"user_msg": user_msg, "assistant_msg": assistant_msg, "timestamp": ts,
                   "importance_score": 0.5, "interaction_id": mid}
    client.hset(f"memory:episodic:{mid}", mapping={
        "interaction": json.dumps(interaction), "embedding": json.dumps([0.0] * 384),
        "tags": json.dumps([]), "stored_at": ts})
    client.zadd("memory:episodic:index", {mid: ts})


def test_import_is_private_idempotent_and_recallable(redis_client, tmp_path, encoder):
    legacy_episode(redis_client, "a1", "My workshop is in the back shed", "Got it.", 1_700_000_000.0)
    legacy_episode(redis_client, "a2", "hi", "Hey!", 1_700_000_100.0)  # filler: skipped
    legacy_episode(redis_client, "a3", "The Jaguar's fuel pump fuse is F81, twenty amps", "Noted.", 1_700_000_200.0)
    redis_client.zadd("memory:episodic:index", {"ghost": 1_700_000_300.0})  # index without a hash
    redis_client.hset("memory:core", mapping={"name": json.dumps("Jack"),
                                              "preferences.coffee": json.dumps("black, one sugar")})
    store = MemoryStore(tmp_path / "sc.db", encoder)
    try:
        dry = run(redis_client, store, "jack", dry_run=True)
        assert store.stats()["memories"] == 0
        assert (dry.episodic_imported, dry.core_imported, dry.skipped) == (2, 2, 2)

        first = run(redis_client, store, "jack", dry_run=False)
        n = store.stats()["memories"]
        assert n == 4 and first.errors == 0
        run(redis_client, store, "jack", dry_run=False)
        assert store.stats()["memories"] == n, "second import must not duplicate"

        jack = store.open_session(["jack"], idle_s=60)
        partner = store.open_session(["partner"], idle_s=60)
        got = store.recall(jack, "which fuse is the fuel pump", k=3, min_score=0.3)
        assert any("F81" in m.text for m in got)
        assert any(abs(m.ts - 1_700_000_200.0) < 1 for m in got), "original timestamps are kept"
        assert not store.recall(partner, "which fuse is the fuel pump", k=3, min_score=0.0)
        assert any("black, one sugar" in m.text for m in store.recall(jack, "how do I take coffee", k=3, min_score=0.2))
        assert redis_client.zcard("memory:episodic:index") == 4, "Redis is read-only for the import"
    finally:
        store.close()


def test_unexpected_layout_stops_before_writing(redis_client, tmp_path, encoder):
    """nanob's Redis has never been seen. A layout the legacy engine doesn't write
    must stop the import with a clear message, not a traceback halfway through."""
    from sc.migrate import LayoutError

    legacy_episode(redis_client, "a1", "My workshop is in the back shed", "Got it.", 1_700_000_000.0)
    redis_client.set("memory:core", json.dumps({"name": "Jack"}))  # a string, not a hash
    store = MemoryStore(tmp_path / "sc.db", encoder)
    try:
        with pytest.raises(LayoutError, match="memory:core is a string, expected a hash"):
            run(redis_client, store, "jack", dry_run=False)
        assert store.stats()["memories"] == 0, "nothing is imported from a layout that doesn't match"
    finally:
        store.close()


def test_one_malformed_episode_is_counted_not_fatal(redis_client, tmp_path, encoder):
    legacy_episode(redis_client, "a1", "My workshop is in the back shed", "Got it.", 1_700_000_000.0)
    redis_client.set("memory:episodic:bad", "not a hash")
    redis_client.zadd("memory:episodic:index", {"bad": 1_700_000_050.0})
    store = MemoryStore(tmp_path / "sc.db", encoder)
    try:
        report = run(redis_client, store, "jack", dry_run=False)
        assert (report.episodic_imported, report.errors) == (1, 1)
    finally:
        store.close()


def athena_dbs(tmp_path):
    """ATHENA's two SQLite files, with the columns nano-desktop's copies have (2026-12-13)."""
    import sqlite3

    legacy = tmp_path / "athena"
    legacy.mkdir()
    mem, exp = legacy / "memory.db", legacy / "explicit-memory-v1.sqlite3"
    m = sqlite3.connect(mem)
    m.executescript("""
        CREATE TABLE conversations(id INTEGER PRIMARY KEY, ts REAL, user_text TEXT, assistant_text TEXT,
                                   tool_used TEXT, topic TEXT);
        CREATE TABLE facts(id INTEGER PRIMARY KEY, ts REAL, key TEXT, value TEXT, source TEXT);
        CREATE TABLE summaries(id INTEGER PRIMARY KEY, ts REAL, session_id TEXT, summary TEXT, turn_count INTEGER);
    """)
    m.executemany("INSERT INTO conversations(ts, user_text, assistant_text) VALUES (?,?,?)", [
        (1_788_766_086.4, "The Jaguar's fuel pump fuse is F81, twenty amps", "Noted."),
        (1_788_766_092.9, "hi", "Hey!"),                                   # filler: skipped
        (1_788_766_100.0, "what's the weather like tomorrow?", "Sunny."),  # question: skipped
        (1_788_766_200.0, "My workshop is in the back shed", "Got it."),
        (1_788_766_210.0, "Reply exactly: EARLY_CANCEL_READY.", "EARLY_CANCEL_READY."),          # test probe
        (1_788_766_220.0, "Save a note: NOTE_ROUTER_AUTHORIZED_SYNTHETIC_TEST_20261007", "Saved."),  # test probe
        (1_788_766_230.0, "Please say that the voice test is complete.", "Done."),                # test probe
    ])
    m.executemany("INSERT INTO facts(ts, key, value, source) VALUES (?,?,?,?)", [
        (1_788_766_300.0, "preferred_speaker", "the Sonos Move", "explicit"),
        (1_788_766_301.0, "watches_tv", '"most evenings"', "observed"),
        (1_788_766_302.0, "Soap function", "Lowers water surface tension.", "auto"),  # model-inferred: skipped
    ])
    m.execute("INSERT INTO summaries(ts, summary) VALUES (1788766400, 'The assistant helped with the car.')")
    m.commit()
    m.close()
    e = sqlite3.connect(exp)
    e.executescript("""
        CREATE TABLE records(id INTEGER PRIMARY KEY, key TEXT, value TEXT, source_text TEXT, session TEXT,
                             created_at REAL, updated_at REAL, status TEXT, supersedes INTEGER, source_type TEXT);
    """)
    e.executemany("INSERT INTO records(key, value, status, created_at) VALUES (?,?,?,?)", [
        ("favourite colour", "green", "forgotten", 1_788_800_000.0),    # was forgotten: must stay forgotten
        ("snack", "salt and vinegar chips", "superseded", 1_788_800_001.0),
        ("bin night", "Tuesday", "active", 1_788_800_002.0),
    ])
    e.commit()
    e.close()
    return mem, exp


def test_athena_sqlite_import(tmp_path, encoder):
    from sc.migrate import run_athena

    mem, exp = athena_dbs(tmp_path)
    before = (mem.read_bytes(), exp.read_bytes())
    store = MemoryStore(tmp_path / "sc.db", encoder)
    try:
        dry = run_athena(mem, exp, store, "jack", dry_run=True, conversations=True)
        assert store.stats()["memories"] == 0, "a dry run writes nothing"
        assert (dry.episodic_seen, dry.episodic_imported, dry.probes_skipped) == (7, 2, 3)
        assert (dry.core_seen, dry.core_imported) == (3, 2)
        assert (dry.explicit_seen, dry.explicit_imported) == (3, 1)
        assert dry.summaries_not_imported == 1 and dry.errors == 0

        run_athena(mem, exp, store, "jack", dry_run=False, conversations=True)
        n = store.stats()["memories"]
        assert n == 5
        run_athena(mem, exp, store, "jack", dry_run=False, conversations=True)
        assert store.stats()["memories"] == n, "second import must not duplicate"

        jack = store.open_session(["jack"], idle_s=60)
        partner = store.open_session(["partner"], idle_s=60)
        got = store.recall(jack, "which fuse is the fuel pump", k=3, min_score=0.3)
        assert any("F81" in m.text for m in got)
        assert any(abs(m.ts - 1_788_766_086.4) < 1 for m in got), "original timestamps are kept"
        assert not store.recall(partner, "which fuse is the fuel pump", k=3, min_score=0.0), "private to jack"
        texts = [m.text for m in store.recall(jack, "favourite colour green snack chips", k=10, min_score=0.0)]
        assert not any("green" in t or "vinegar" in t for t in texts), "forgotten/superseded records stay out"
        assert not any("assistant helped" in t for t in texts), "the old model's summaries are not memories"
        assert not any("surface tension" in t for t in texts), "model-inferred facts are not memories"
        probes = [m.text for m in store.recall(jack, "reply exactly cancel ready synthetic note voice test", k=10,
                                               min_score=0.0)]
        assert not any("READY" in t or "SYNTHETIC" in t or "voice test" in t for t in probes), "probes skipped"
        assert (mem.read_bytes(), exp.read_bytes()) == before, "the legacy files are only read"
        assert sorted(p.name for p in mem.parent.iterdir()) == ["explicit-memory-v1.sqlite3", "memory.db"], \
            "no -wal/-shm created next to the legacy files"
    finally:
        store.close()


def test_athena_wrong_layout_stops_before_writing(tmp_path, encoder):
    import sqlite3

    from sc.migrate import LayoutError, run_athena

    odd = tmp_path / "memory.db"
    sqlite3.connect(odd).execute("CREATE TABLE conversations(id INTEGER, text TEXT)").connection.commit()
    store = MemoryStore(tmp_path / "sc.db", encoder)
    try:
        with pytest.raises(LayoutError, match="conversations lacks"):
            run_athena(odd, None, store, "jack", dry_run=False)
        assert store.stats()["memories"] == 0
    finally:
        store.close()


def test_athena_default_imports_facts_not_the_conversation_log(tmp_path, encoder):
    from sc.migrate import run_athena

    mem, exp = athena_dbs(tmp_path)
    store = MemoryStore(tmp_path / "sc.db", encoder)
    try:
        report = run_athena(mem, exp, store, "jack", dry_run=False)
        assert (report.episodic_imported, report.conversations_not_imported) == (0, 7)
        assert (report.core_imported, report.explicit_imported) == (2, 1)
        assert store.stats()["memories"] == 3
        jack = store.open_session(["jack"], idle_s=60)
        assert any("Sonos Move" in m.text for m in store.recall(jack, "which speaker do I like", k=3, min_score=0.2))
    finally:
        store.close()
