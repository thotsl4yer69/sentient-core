"""tools/sc_mind_purge.py: removes the made-up test facts from every store, by their words, and nothing real."""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import time
from pathlib import Path

from sc.facts import FactStore
from sc.learn import LearnStore
from sc.memory import MemoryStore
from sc.workspace import WorkStore

from .test_mind import BagEncoder

TOOL = Path(__file__).resolve().parents[2] / "tools" / "sc_mind_purge.py"


def load():
    spec = importlib.util.spec_from_file_location("sc_mind_purge", TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def build(tmp_path: Path) -> Path:
    db = tmp_path / "sc.db"
    store = MemoryStore(db, BagEncoder())
    facts = FactStore(store)
    learn = LearnStore(store)
    now = time.time()
    s = store.open_session(["jack"], idle_s=1800, now=now - 60)
    store.log(s, "user", "jack", "Hi Cortana, I'm testing you. My favourite colour is teal.", now=now - 60)
    store.log(s, "assistant", "cortana", "Teal, lovely choice.", now=now - 59)
    store.log(s, "user", "jack", "My Orin is in the garage next to the Jaguar.", now=now - 50)
    store.log(s, "assistant", "cortana", "Good spot for it.", now=now - 49)
    store.log(s, "user", "jack", "hello", now=now - 40)
    store.log(s, "assistant", "cortana", "Hello Jack! Teal's still your favourite, I notice.", now=now - 39)
    store.remember(s, "jack", "Remember that my dog Biscuit is a kelpie", now=now - 30)
    store.remember(s, "jack", "My Orin is in the garage next to the Jaguar.", now=now - 20)
    facts.add("jack", ["jack"], "Jack has a kelpie called Biscuit.")
    facts.add("jack", ["jack"], "Jack's Orin lives in the garage.")
    facts.set_block("self", "- Jack likes short answers.\n- Jack's favourite colour is teal.")
    learn.add_episode(s, "jack and Cortana talked about Biscuit the kelpie and the colour teal.")

    return db


def counts(db: Path) -> dict[str, int]:
    c = sqlite3.connect(db)
    out = {t: c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
           for t in ("messages", "memories", "facts", "episodes", "episodes_fts")}
    c.close()
    return out


def test_dry_run_changes_nothing(tmp_path, capsys):
    db = build(tmp_path)
    before = counts(db)
    assert load().main(["--db", str(db), "--voice-toml", str(tmp_path / "none"), "--personality",
                        str(tmp_path)]) == 0
    assert counts(db) == before
    out = capsys.readouterr().out
    assert "would remove" in out and "Biscuit" in out and "nothing changed" in out


def test_apply_purges_every_store_and_check_proves_it(tmp_path, capsys):
    db = build(tmp_path)
    voice = tmp_path / "voice.toml"
    voice.write_text('stt_prompt = "Cortana, Jack, Biscuit, nanob, Sentient Core."\n')
    persona = tmp_path / "personality"
    persona.mkdir()
    (persona / "cortana.md").write_text("You are Cortana.\n")
    tool = load()
    common = ["--db", str(db), "--voice-toml", str(voice), "--personality", str(persona)]
    assert tool.main([*common, "--check"]) == 1
    assert tool.main([*common, "--apply", "--force"]) == 0
    capsys.readouterr()
    assert tool.main([*common, "--check"]) == 0
    out = capsys.readouterr().out
    assert "RESULT: CLEAN" in out and "open sessions that would replay old turns: 0" in out
    assert "possibly real" not in out  # nothing left to ask about

    c = sqlite3.connect(db)
    msgs = [r[0] for r in c.execute("SELECT content FROM messages ORDER BY id")]
    # the test line and her reply are gone; her reply that repeated it is gone; the real turn stays
    assert msgs == ["My Orin is in the garage next to the Jaguar.", "Good spot for it.", "hello"]
    assert [r[0] for r in c.execute("SELECT text FROM memories")] == ["My Orin is in the garage next to the Jaguar."]
    assert [r[0] for r in c.execute("SELECT text FROM facts")] == ["Jack's Orin lives in the garage."]
    notes = c.execute("SELECT text FROM core_blocks WHERE name='self' ORDER BY version DESC").fetchone()[0]
    assert notes == "- Jack likes short answers."
    assert c.execute("SELECT COUNT(*) FROM episodes").fetchone()[0] == 0
    assert c.execute("SELECT COUNT(*) FROM episodes_fts").fetchone()[0] == 0
    c.close()
    assert "Biscuit" not in voice.read_text() and "nanob" in voice.read_text()
    backups = list(tmp_path.glob("sc.db.before-purge-*"))
    assert any(p.suffix == ".json" for p in backups)
    record = json.loads(next(p for p in backups if p.suffix == ".json").read_text())
    assert any("kelpie" in json.dumps(v) for v in record.values())
    # the backup still holds everything, for undo
    b = sqlite3.connect(next(p for p in backups if p.suffix != ".json"))
    assert b.execute("SELECT COUNT(*) FROM facts").fetchone()[0] == 2
    b.close()


def test_refuses_while_core_runs_without_force(tmp_path, monkeypatch, capsys):
    db = build(tmp_path)
    tool = load()
    monkeypatch.setattr(tool, "core_active", lambda: True)
    assert tool.main(["--db", str(db), "--apply"]) == 2
    assert "stop it first" in capsys.readouterr().err


def test_jacks_16_dec_set_goes_and_the_x_type_stays(tmp_path, capsys):
    """Jack, 16 Dec: Sarah, the Blue Mountains/Moss Vale trip and fuse 12 were made up; the X-Type is real."""
    db = tmp_path / "sc.db"
    store = MemoryStore(db, BagEncoder())
    facts, learn, work = FactStore(store), LearnStore(store), WorkStore(store)
    now = time.time()
    s = store.open_session(["jack"], idle_s=1800, now=now - 60)
    store.log(s, "user", "jack", "Remember this: I drive a 2004 Jaguar X-Type.", now=now - 60)
    store.log(s, "assistant", "cortana", "I've noted that you drive a 2004 Jaguar X-Type.", now=now - 59)
    store.log(s, "user", "jack", "Which fuse is the Jaguar's fuel pump? Answer briefly.", now=now - 58)
    store.log(s, "assistant", "cortana", "Number 12.", now=now - 57)
    store.remember(s, "jack", "Remember this: I drive a 2004 Jaguar X-Type.", now=now - 50)
    for f in ("Jack's mechanic is called Sarah.", "Jack wants to travel to the Blue Mountains next weekend.",
              "Jack's Jaguar has fuse number 12 for the fuel pump.",
              "Jack plans to travel to the Blue Mountains next weekend to visit his sister in the town of Moss Vale.",
              "Jack drives a 2004 Jaguar X-Type."):
        facts.add("jack", ["jack"], f)
    facts.set_block("self", "- Jack drives a 2004 Jaguar X-Type.\n- Jack's mechanic is Sarah.")
    learn.add_episode(s, "Jack asked which fuse runs the fuel pump and mentioned Moss Vale.")
    work.add_note("jack", "Sarah the mechanic, fuse 12")
    work.add_note("jack", "Jaguar X-Type service due in March")
    work.set_summary(s.id, 4, "Jack planned a Blue Mountains trip.")

    tool = load()
    common = ["--db", str(db), "--voice-toml", str(tmp_path / "none"), "--personality", str(tmp_path / "none")]
    assert tool.main([*common, "--apply", "--force"]) == 0
    capsys.readouterr()
    assert tool.main([*common, "--check"]) == 0
    out = capsys.readouterr().out
    assert "RESULT: CLEAN" in out and "possibly real" not in out

    c = sqlite3.connect(db)
    assert [r[0] for r in c.execute("SELECT content FROM messages ORDER BY id")] == [
        "Remember this: I drive a 2004 Jaguar X-Type.", "I've noted that you drive a 2004 Jaguar X-Type."]
    assert [r[0] for r in c.execute("SELECT text FROM memories")] == ["Remember this: I drive a 2004 Jaguar X-Type."]
    assert [r[0] for r in c.execute("SELECT text FROM facts")] == ["Jack drives a 2004 Jaguar X-Type."]
    notes = c.execute("SELECT text FROM core_blocks WHERE name='self' ORDER BY version DESC").fetchone()[0]
    assert notes == "- Jack drives a 2004 Jaguar X-Type."
    assert c.execute("SELECT COUNT(*) FROM episodes").fetchone()[0] == 0
    assert c.execute("SELECT COUNT(*) FROM episodes_fts").fetchone()[0] == 0
    assert [r[0] for r in c.execute("SELECT text FROM notes")] == ["Jaguar X-Type service due in March"]
    assert [r[0] for r in c.execute("SELECT text FROM notes_fts")] == ["Jaguar X-Type service due in March"]
    assert c.execute("SELECT COUNT(*) FROM talk_summaries").fetchone()[0] == 0
    c.close()
