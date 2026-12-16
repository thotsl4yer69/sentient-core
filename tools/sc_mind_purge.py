#!/usr/bin/env python3
"""Purge the made-up test facts (Biscuit the kelpie, teal, ...) from every place Cortana keeps them.

sc_mind_clean.py only matched test lines word for word, so paraphrases, her own replies that repeat
them ("Teal's still your favourite"), facts and notes the mind wrote from them, and lines from other
test scripts all survived. This works by the facts' own words instead, everywhere they can live:

* sc.db, every text column of every table: chat log (both sides; the reply after a matching line goes
  too), raw memories, facts, her own notes (core_blocks: only the matching lines come out), lessons,
  diary episodes and their search index;
* open sessions: closed, so the next chat starts without replaying old turns;
* /etc/sc/voice.toml: "Biscuit" taken out of the speech-to-text hint;
* /opt/sc/personality/*.md: only reported (it's her personality; not edited).

Sarah, the Blue Mountains/Moss Vale trip and fuse 12 for the fuel pump were made up as well (Jack, 16 Dec)
and go too. "I drive a 2004 Jaguar X-Type" is true and stays: nothing matches it.

    sudo /opt/sc/venv/bin/python tools/sc_mind_purge.py              # list what would go, change nothing
    sudo /opt/sc/venv/bin/python tools/sc_mind_purge.py --apply      # back up, then purge
    sudo /opt/sc/venv/bin/python tools/sc_mind_purge.py --check      # prove it: exit 0 only if none left

--apply backs the database up first (online, integrity-checked) and writes every removed row to a JSON
file next to the backup. sc-core must be stopped (it keeps the memory index in RAM).
Undo: stop sc-core, copy the backup over /var/lib/sc/sc.db, start sc-core. Standard library only.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

# Only the test scripts' made-up facts, worded tightly enough not to hit ordinary talk.
TEST_TERMS = [
    r"\bbiscuit\b", r"\bkelpies?\b", r"\bteal\b", r"rogan josh",
    r"brother'?s? (name is|is called|called) sam\b", r"born in bendigo", r"\bcollingwood\b",
    r"workshop is in the back shed", r"black with one sugar", r"hallway cupboard", r"\bbass guitar\b",
    r"\bcoriander\b", r"holden commodore", r"half marathon", r"under the blue pot",
    r"night shifts? on thursdays?", r"cat (called |named )?pixel\b", r"pixel only eats", r"visit iceland",
    r"dave in eaglehawk", r"mechanic is (called )?dave", r"\bf81\b", r"keeping a jetson cool",
    r"witty about mondays", r"\bquick test\b", r"i'?m testing you",
    # Jack, 16 Dec: these were made up too (they used to be listed as "possibly real").
    r"\bsarah\b", r"blue mountains", r"moss vale", r"\bfuse (?:number |no\.? ?|#)?12\b",
    r"\bfuse\b[^.\n]{0,40}\bfuel pump\b", r"\bfuel pump\b[^.\n]{0,40}\bfuse\b",
]
# Possibly real: shown by --check, never removed. Jack confirmed "I drive a 2004 Jaguar X-Type" is true,
# so nothing is left to ask about; the list stays for the next unsure word.
ASK_TERMS: list[str] = []

ROW_TABLES = ("memories", "facts", "lessons", "episodes", "talk_summaries", "notes")
FTS = {"episodes": "episodes_fts", "notes": "notes_fts"}   # row table -> its search index (same rowid)   # a matching row is deleted whole; other tables are only listed


def rx(terms: list[str]) -> re.Pattern:
    return re.compile("|".join(f"(?:{t})" for t in terms), re.IGNORECASE)


def text_columns(db: sqlite3.Connection) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"):
        if "_fts" in name:
            continue
        cols = [r[1] for r in db.execute(f'PRAGMA table_info("{name}")')
                if (r[2] or "").upper() in ("TEXT", "") and r[1] != "embedding"]
        if cols:
            out[name] = cols
    return out


def find(db: sqlite3.Connection, pat: re.Pattern) -> dict[str, list[tuple]]:
    """Every row in every table with a text column that matches, as (rowid, column, text)."""
    hits: dict[str, list[tuple]] = {}
    for table, cols in text_columns(db).items():
        sel = ", ".join(f'"{c}"' for c in cols)
        for row in db.execute(f'SELECT rowid, {sel} FROM "{table}"'):
            for col, val in zip(cols, row[1:]):
                if isinstance(val, str) and pat.search(val):
                    hits.setdefault(table, []).append((row[0], col, val))
                    break
    for fts in FTS.values():   # search indexes: recall reads these too
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name=?", (fts,)).fetchone():
            continue
        cols = [r[1] for r in db.execute(f'PRAGMA table_info("{fts}")')]
        for row in db.execute(f'SELECT rowid, {", ".join(cols)} FROM "{fts}"'):
            for col, val in zip(cols, row[1:]):
                if isinstance(val, str) and pat.search(val):
                    hits.setdefault(fts, []).append((row[0], col, val))
                    break
    return hits


def open_sessions(db: sqlite3.Connection, now: float, idle_s: float = 1800.0) -> int:
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='sessions'").fetchone():
        return 0
    return db.execute("SELECT COUNT(*) FROM sessions WHERE last_active > ?", (now - idle_s,)).fetchone()[0]


def purge(db: sqlite3.Connection, pat: re.Pattern, now: float) -> dict[str, list]:
    """Remove every match. Returns what was removed, for the JSON record."""
    removed: dict[str, list] = {}
    hits = find(db, pat)
    for table, rows in hits.items():
        if table == "messages":
            gone = []
            for rowid, _, _ in rows:
                row = db.execute("SELECT id, session_id, role, speaker, content, ts FROM messages WHERE id=?",
                                 (rowid,)).fetchone()
                if row is None:
                    continue
                gone.append(row)
                db.execute("DELETE FROM messages WHERE id=?", (rowid,))
                if row[2] == "user":   # her answer to a test line goes with it
                    nxt = db.execute("SELECT id, session_id, role, speaker, content, ts FROM messages "
                                     "WHERE session_id=? AND id>? ORDER BY id LIMIT 1", (row[1], rowid)).fetchone()
                    if nxt and nxt[2] == "assistant":
                        gone.append(nxt)
                        db.execute("DELETE FROM messages WHERE id=?", (nxt[0],))
            removed["messages"] = gone
        elif table == "core_blocks":
            changed = []
            for rowid, _, text in rows:
                keep = "\n".join(ln for ln in text.splitlines() if not pat.search(ln))
                db.execute("UPDATE core_blocks SET text=? WHERE rowid=?", (keep, rowid))
                changed.append({"rowid": rowid, "before": text, "after": keep})
            removed["core_blocks"] = changed
        elif table in FTS.values():
            for rowid, _, _ in rows:
                db.execute(f'DELETE FROM "{table}" WHERE rowid=?', (rowid,))
            removed[table] = [r[0] for r in rows]
        elif table in ROW_TABLES:
            cols = [r[1] for r in db.execute(f'PRAGMA table_info("{table}")') if r[1] != "embedding"]
            sel = ", ".join(f'"{c}"' for c in cols)
            gone = []
            for rowid, _, _ in rows:
                row = db.execute(f'SELECT {sel} FROM "{table}" WHERE rowid=?', (rowid,)).fetchone()
                if row is not None:
                    gone.append(dict(zip(cols, row)))
                    db.execute(f'DELETE FROM "{table}" WHERE rowid=?', (rowid,))
                    fts = FTS.get(table)
                    if fts and db.execute("SELECT 1 FROM sqlite_master WHERE name=?", (fts,)).fetchone():
                        db.execute(f'DELETE FROM "{fts}" WHERE rowid=?', (rowid,))
            removed[table] = gone
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='sessions'").fetchone():
        n = db.execute("UPDATE sessions SET last_active = MIN(last_active, ?) WHERE last_active > ?",
                       (now - 7200, now - 7200)).rowcount
        removed["sessions_closed"] = [n]
    return removed


def fix_voice(path: Path, apply: bool) -> str | None:
    if not path.is_file():
        return None
    text = path.read_text()
    new = re.sub(r"\s*\bBiscuit\b,?", "", text)
    if new == text:
        return None
    if apply:
        shutil.copy2(path, path.with_name(path.name + f".before-purge-{int(time.time())}"))
        path.write_text(new)
    return f"{path}: 'Biscuit' {'removed from' if apply else 'would come out of'} the speech hint"


def scan_files(paths: list[Path], pat: re.Pattern) -> list[str]:
    out = []
    for p in paths:
        try:
            for n, ln in enumerate(p.read_text(errors="replace").splitlines(), 1):
                if pat.search(ln):
                    out.append(f"{p}:{n}: {ln.strip()[:120]}")
        except OSError:
            continue
    return out


def backup(db_path: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    src, dst = sqlite3.connect(db_path), sqlite3.connect(dest)
    try:
        src.backup(dst)
        ok = dst.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        dst.close()
        src.close()
    if ok != "ok":
        sys.exit(f"backup failed its integrity check ({ok}); nothing changed")
    dest.chmod(0o600)


def core_active() -> bool:
    try:
        r = subprocess.run(["systemctl", "is-active", "sc-core.service"], capture_output=True, text=True, timeout=10, check=False)
        return r.stdout.strip() == "active"
    except (OSError, subprocess.SubprocessError):
        return False


def summary(hits: dict[str, list[tuple]]) -> list[str]:
    lines = []
    for table, rows in sorted(hits.items()):
        lines.append(f"  {table}: {len(rows)}")
        for _, _, text in rows[:6]:
            lines.append(f"      {' '.join(text.split())[:110]}")
        if len(rows) > 6:
            lines.append(f"      ... and {len(rows) - 6} more")
    return lines


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--db", type=Path, default=Path("/var/lib/sc/sc.db"))
    p.add_argument("--voice-toml", type=Path, default=Path("/etc/sc/voice.toml"))
    p.add_argument("--personality", type=Path, default=Path("/opt/sc/personality"))
    p.add_argument("--apply", action="store_true", help="back up, then remove")
    p.add_argument("--check", action="store_true", help="exit 0 only if no test fact is left anywhere")
    p.add_argument("--backup", type=Path, help="where --apply puts the backup (default next to the db)")
    p.add_argument("--force", action="store_true", help="apply even while sc-core is running")
    args = p.parse_args(argv)
    if not args.db.is_file():
        print(f"no database at {args.db}", file=sys.stderr)
        return 2
    test = rx(TEST_TERMS)
    ask = rx(ASK_TERMS) if ASK_TERMS else None
    now = time.time()
    persona = sorted(args.personality.glob("*.md")) if args.personality.is_dir() else []

    if args.check:
        db = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
        hits = find(db, test)
        live = open_sessions(db, now)
        maybe = find(db, ask) if ask else {}
        db.close()
        voice = scan_files([args.voice_toml], rx([r"\bbiscuit\b"]))
        files = scan_files(persona, test)
        left = sum(len(v) for v in hits.values()) + len(voice) + len(files)
        print("test facts left in sc.db:", "none" if not hits else "")
        print("\n".join(summary(hits)))
        print(f"speech hint (voice.toml): {'clean' if not voice else voice[0]}")
        print(f"personality files: {'clean' if not files else ''}")
        for f in files:
            print("  " + f)
        print(f"open sessions that would replay old turns: {live}")
        if maybe:
            print("possibly real, NOT removed; check these are true:")
            print("\n".join(summary(maybe)))
        print("RESULT:", "CLEAN" if left == 0 else f"{left} still there")
        return 0 if left == 0 else 1

    if args.apply and core_active() and not args.force:
        print("sc-core is running; stop it first (sudo systemctl stop sc-core) or pass --force", file=sys.stderr)
        return 2
    db = sqlite3.connect(args.db)
    hits = find(db, test)
    print(f"{'removing' if args.apply else 'would remove'} from {args.db}:")
    print("\n".join(summary(hits)) or "  nothing")
    print(f"  open sessions to close: {open_sessions(db, now)}")
    for f in scan_files(persona, test):
        print("  personality (not edited): " + f)
    if not args.apply:
        db.close()
        msg = fix_voice(args.voice_toml, apply=False)
        if msg:
            print("  " + msg)
        print("nothing changed (add --apply)")
        return 0
    db.close()
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dest = args.backup or args.db.with_name(f"sc.db.before-purge-{stamp}")
    backup(args.db, dest)
    print(f"backup: {dest}")
    db = sqlite3.connect(args.db)
    try:
        with db:
            removed = purge(db, test, now)
    finally:
        db.close()
    record = dest.with_name(dest.name + ".removed.json")
    record.write_text(json.dumps(removed, indent=1, default=str))
    record.chmod(0o600)
    print(f"removed rows saved to: {record}")
    msg = fix_voice(args.voice_toml, apply=True)
    if msg:
        print(msg)
    print("done; run with --check to prove it")
    return 0


if __name__ == "__main__":
    sys.exit(main())
