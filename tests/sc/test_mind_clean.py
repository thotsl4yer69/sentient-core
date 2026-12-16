"""tools/sc_mind_clean.py: removes the acceptance-test lines from a real-shaped database, and only those."""

from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path

from sc.facts import FactStore
from sc.learn import LearnStore
from sc.memory import MemoryStore

from .test_mind import BagEncoder

TOOL = Path(__file__).resolve().parents[2] / "tools" / "sc_mind_clean.py"


def load():
    spec = importlib.util.spec_from_file_location("sc_mind_clean", TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def build(path: Path) -> dict:
    store = MemoryStore(path, BagEncoder())
    facts = FactStore(store)
    LearnStore(store)  # the learning tables exist, as on the Orin after the upgrade
    test = store.open_session(["jack"], idle_s=60, now=1000.0)
    for line in ("Remember this: My dog is called Biscuit and she's a kelpie.",
                 "Hi Cortana, quick test. My favourite colour is teal."):
        store.log(test, "user", "jack", line, now=1001.0)
        store.remember(test, "jack", line, now=1001.0)
        store.log(test, "assistant", "jack", "Got it.", now=1002.0)
    real = store.open_session(["jack"], idle_s=60, now=90000.0)
    store.log(real, "user", "jack", "my mechanic is Sarah in Kangaroo Flat", now=90001.0)
    ids = [r[0] for r in store._db.execute("SELECT id FROM messages WHERE role='user' ORDER BY id")]
    real_id = ids.pop()
    store.remember(real, "jack", "my mechanic is Sarah in Kangaroo Flat", now=90001.0)
    fake = facts.add("jack", ["jack"], "Jack has a kelpie called Biscuit.", sources=ids[:1])
    mixed = facts.add("jack", ["jack"], "Jack likes teal and his mechanic is Sarah.", sources=[ids[1], real_id])
    kept = facts.add("jack", ["jack"], "Jack's mechanic is Sarah.", sources=[real_id])
    facts.mark(test.id, max(ids))
    store.close()
    return {"fake": fake, "mixed": mixed, "kept": kept, "test_session": test.id}


def test_lists_first_then_removes_only_the_test_lines(tmp_path, capsys):
    db_path = tmp_path / "sc.db"
    ids = build(db_path)
    tool = load()
    assert tool.main(["--db", str(db_path)]) == 0
    out = capsys.readouterr().out
    assert "2 test lines and 2 replies" in out and "Jack has a kelpie called Biscuit." in out
    assert "? Jack likes teal" in out and "nothing changed" in out
    db = sqlite3.connect(db_path)
    assert db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 5  # the listing changed nothing
    db.close()

    assert tool.main(["--db", str(db_path), "--apply", "--force", "--backup", str(tmp_path / "bk.db")]) == 0
    assert "integrity ok" in capsys.readouterr().out
    db = sqlite3.connect(db_path)
    assert [r[0] for r in db.execute("SELECT content FROM messages")] == ["my mechanic is Sarah in Kangaroo Flat"]
    assert [r[0] for r in db.execute("SELECT text FROM memories")] == ["my mechanic is Sarah in Kangaroo Flat"]
    facts = {r[0] for r in db.execute("SELECT id FROM facts")}
    assert ids["fake"] not in facts and {ids["mixed"], ids["kept"]} <= facts
    assert db.execute("SELECT COUNT(*) FROM sessions WHERE id=?", (ids["test_session"],)).fetchone()[0] == 0
    assert db.execute("SELECT COUNT(*) FROM consolidation").fetchone()[0] == 0
    db.close()
    bk = sqlite3.connect(tmp_path / "bk.db")
    assert bk.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 5  # the backup has everything
    bk.close()
    MemoryStore(db_path, BagEncoder()).close()  # sc-core still opens it
    assert tool.main(["--db", str(db_path), "--show"]) == 0
    shown = capsys.readouterr().out
    assert "Sarah" in shown and "Biscuit" not in shown
