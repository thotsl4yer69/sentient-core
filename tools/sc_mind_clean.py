#!/usr/bin/env python3
"""Take the acceptance-test lines out of Cortana's memory (sc.db).

tools/sc_acceptance.py used to talk as the owner, so its made-up facts ("My dog is called Biscuit and
she's a kelpie", "I drive a 2004 Jaguar X-Type", "My favourite colour is teal", ...) were stored as the
owner's real memories, and the mind then distilled them into facts. This removes them:

* user messages that are exactly an acceptance prompt, and her reply right after each,
* memories made from those lines,
* facts whose every source was one of those lines (facts that also came from real lines are only listed),
* sessions left empty, with their consolidation and learning marks.

Nothing else is touched. It lists everything first; --apply makes the change, after an online backup of
the database (integrity-checked). sc-core must be stopped (it keeps the memory index in RAM).

    sudo /opt/sc/venv/bin/python tools/sc_mind_clean.py                 # list what would go
    sudo /opt/sc/venv/bin/python tools/sc_mind_clean.py --apply         # back up, then remove
    sudo /opt/sc/venv/bin/python tools/sc_mind_clean.py --show          # what's left: facts, memories, notes

Undo: stop sc-core, copy the backup it printed over /var/lib/sc/sc.db, start sc-core.
Standard library only.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _acceptance():
    spec = importlib.util.spec_from_file_location("sc_acceptance", HERE / "sc_acceptance.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def norm(text: str) -> str:
    return re.sub(r"[\s.!?,]+$", "", " ".join(text.lower().split()))


def fixture_lines() -> set[str]:
    acc = _acceptance()
    lines: set[str] = set()
    for fact, question, _ in acc.FACTS:
        lines |= {norm(fact), norm("Remember this: " + fact), norm(question), norm(question + " Answer briefly.")}
    for fact, question, _ in acc.PRIVATE:
        lines |= {norm(fact), norm(question)}
    lines |= {norm(p) for p in acc.TEXT_PROMPTS}
    lines.add(norm(acc.RESOURCE_PROMPT))
    return lines


def sc_core_running() -> bool:
    if shutil.which("systemctl") is None:
        return False
    out = subprocess.run(["systemctl", "is-active", "sc-core.service"], capture_output=True, text=True, check=False)
    return out.stdout.strip() == "active"


def has_table(db: sqlite3.Connection, name: str) -> bool:
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def plan(db: sqlite3.Connection, fixtures: set[str]) -> dict:
    users = [(mid, sid) for mid, sid, content in
             db.execute("SELECT id, session_id, content FROM messages WHERE role='user'") if norm(content) in fixtures]
    msg_ids = {mid for mid, _ in users}
    replies = set()
    for mid, sid in users:
        row = db.execute("SELECT id, role FROM messages WHERE session_id=? AND id>? ORDER BY id LIMIT 1",
                         (sid, mid)).fetchone()
        if row and row[1] == "assistant":
            replies.add(row[0])
    memories = [(mid, text) for mid, text in db.execute("SELECT id, text FROM memories")
                if norm(text) in fixtures]
    facts_all, facts_mixed = [], []
    if has_table(db, "facts"):
        for fid, text, sources, valid in db.execute("SELECT id, text, sources, valid_until FROM facts"):
            try:
                src = set(json.loads(sources or "[]"))
            except ValueError:
                continue
            if src and src <= msg_ids:
                facts_all.append((fid, text))
            elif src & msg_ids and valid is None:
                facts_mixed.append((fid, text))
    sessions = sorted({sid for _, sid in users})
    return {"user_lines": sorted(msg_ids), "replies": sorted(replies), "memories": memories,
            "facts": facts_all, "facts_mixed": facts_mixed, "sessions": sessions}


def apply(db: sqlite3.Connection, p: dict) -> dict[str, int]:
    gone = p["user_lines"] + p["replies"]
    out = {}
    with db:
        out["messages"] = db.executemany("DELETE FROM messages WHERE id=?", [(i,) for i in gone]).rowcount
        out["memories"] = db.executemany("DELETE FROM memories WHERE id=?", [(i,) for i, _ in p["memories"]]).rowcount
        if p["facts"]:
            ids = [(i,) for i, _ in p["facts"]]
            db.executemany("UPDATE facts SET superseded_by=NULL WHERE superseded_by=?", ids)
            out["facts"] = db.executemany("DELETE FROM facts WHERE id=?", ids).rowcount
        empty = [sid for sid in p["sessions"]
                 if db.execute("SELECT COUNT(*) FROM messages WHERE session_id=?", (sid,)).fetchone()[0] == 0]
        for table in ("consolidation", "learn_marks", "episodes"):
            if has_table(db, table):
                db.executemany(f"DELETE FROM {table} WHERE session_id=?", [(s,) for s in empty])
        if has_table(db, "episodes_fts"):
            db.execute("DELETE FROM episodes_fts WHERE rowid NOT IN (SELECT id FROM episodes)")
        out["sessions"] = db.executemany("DELETE FROM sessions WHERE id=?", [(s,) for s in empty]).rowcount
    return out


def backup(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    a, b = sqlite3.connect(src), sqlite3.connect(dest)
    try:
        a.backup(b)
        ok = b.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        b.close()
        a.close()
    if ok != "ok":
        raise SystemExit(f"backup failed its integrity check ({ok}); nothing was changed")
    dest.chmod(0o600)


def show(db: sqlite3.Connection) -> None:
    if has_table(db, "facts"):
        print("current facts:")
        for subject, text in db.execute("SELECT subject, text FROM facts WHERE valid_until IS NULL ORDER BY id"):
            print(f"  ({subject}) {text}")
    print("memories (what people said, kept word for word):")
    for speaker, text in db.execute("SELECT speaker, text FROM memories ORDER BY id"):
        print(f"  ({speaker}) {text[:140]}")
    if has_table(db, "core_blocks"):
        row = db.execute("SELECT version, text FROM core_blocks WHERE name='self' ORDER BY version DESC LIMIT 1").fetchone()
        if row:
            print(f"her own notes (v{row[0]}):\n  " + row[1].replace("\n", "\n  "))
    if has_table(db, "lessons"):
        print("lessons:")
        for text, applies in db.execute("SELECT text, applies FROM lessons WHERE retired IS NULL ORDER BY id"):
            print(f"  {text} ({applies})")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", type=Path, default=Path("/var/lib/sc/sc.db"))
    ap.add_argument("--apply", action="store_true", help="remove them (after a backup)")
    ap.add_argument("--backup", type=Path, help="where the backup goes (default: next to the database)")
    ap.add_argument("--show", action="store_true", help="print what's left in her memory and stop")
    ap.add_argument("--force", action="store_true", help="skip the sc-core-is-running check (tests)")
    args = ap.parse_args(argv)
    if not args.db.is_file():
        raise SystemExit(f"no database at {args.db}")
    db = sqlite3.connect(args.db)
    try:
        if args.show:
            show(db)
            return 0
        p = plan(db, fixture_lines())
        print(f"acceptance-test lines in {args.db}:")
        print(f"  {len(p['user_lines'])} test lines and {len(p['replies'])} replies to them, "
              f"in {len(p['sessions'])} session(s)")
        print(f"  {len(p['memories'])} memories made from them")
        for _, text in p["memories"][:40]:
            print(f"    - {text[:120]}")
        print(f"  {len(p['facts'])} facts that came only from them")
        for _, text in p["facts"]:
            print(f"    - {text}")
        if p["facts_mixed"]:
            print(f"  {len(p['facts_mixed'])} facts that came partly from them (left alone; check with --show):")
            for _, text in p["facts_mixed"]:
                print(f"    ? {text}")
        if not args.apply:
            print("nothing changed (add --apply to remove them, after a backup)")
            return 0
        if not any((p["user_lines"], p["memories"], p["facts"])):
            print("nothing to remove")
            return 0
        if sc_core_running() and not args.force:
            raise SystemExit("sc-core is running: stop it first (sudo systemctl stop sc-core), then run again")
        db.close()
        dest = args.backup or args.db.with_name(f"{args.db.name}.before-clean-{time.strftime('%Y%m%d-%H%M%S')}")
        backup(args.db, dest)
        print(f"backup: {dest}")
        db = sqlite3.connect(args.db)
        done = apply(db, p)
        ok = db.execute("PRAGMA integrity_check").fetchone()[0]
        print("removed: " + ", ".join(f"{v} {k}" for k, v in done.items()) + f"; integrity {ok}")
        return 0 if ok == "ok" else 1
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
