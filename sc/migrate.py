"""Import legacy memory (Redis, or ATHENA's SQLite files) into the sc-core SQLite store.

    python -m sc.migrate --redis redis://127.0.0.1:6379/0 --owner jack --dry-run
    python -m sc.migrate --redis redis://127.0.0.1:6379/0 --owner jack
    python -m sc.migrate --athena-memory memory.db --athena-explicit explicit-memory-v1.sqlite3 --owner jack --dry-run

Read-only on Redis. Legacy layout (sentient/services/memory/engine.py and
services/memory.py):

* ``memory:episodic:index`` — sorted set of interaction ids by timestamp
* ``memory:episodic:<id>``  — hash; ``interaction`` is JSON with ``user_msg``,
  ``assistant_msg``, ``timestamp``
* ``memory:core``           — hash of curated facts, JSON values

Everything in the legacy store came from one user, so it is imported as that
user's private memory, with origin ``import`` (Phase 5): recallable and labelled
as imported, but excluded from fact consolidation, and never passed off as
something they told Cortana directly. Only this module mints that origin. Only what the person said (``user_msg``) and core facts
become memories; old assistant replies do not. Running it twice is harmless:
near-duplicates heard by the same person are refreshed, not duplicated.

ATHENA (the Orin's previous assistant) kept its memory in SQLite instead, read here
read-only and immutable (ATHENA no longer runs):

* ``memory.db`` ``facts(key, value, source, ts)``: ``source = 'explicit'`` (told to
  remember) at importance 0.9, ``observed`` at 0.5. ``auto`` facts were inferred by the
  old model (on nano-desktop from test prompts: "Soap function = Lowers water surface
  tension") and are not imported, nor are its ``summaries``.
* ``memory.db`` ``conversations(ts, user_text, assistant_text)``: only with
  ``--athena-conversations``. On nano-desktop this table is a raw log of commands
  ("calculate 21 + 21"), test prompts and speech-to-text of the TV, not things worth
  remembering, so it is off by default. When on, what the person said goes through the
  same filter as above; ``assistant_text`` is never imported.
* ``explicit-memory-v1.sqlite3`` ``records(key, value, status, created_at)``: only
  ``status = 'active'``. Forgotten and superseded records stay forgotten.

ATHENA's acceptance runs talked to it through the same table ("Reply exactly:
EARLY_CANCEL_READY.", "synthetic" notes, "the voice test is complete"). Those probes
(``_PROBE``) are not memories and are skipped.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path

from sc.config import load_settings
from sc.memory import MemoryStore, Session, people
from sc.memory_gate import IMPORT

logger = logging.getLogger("sc.migrate")

EPISODIC_INDEX = "memory:episodic:index"
EPISODIC = "memory:episodic"
CORE = "memory:core"


@dataclass
class Report:
    episodic_seen: int = 0
    episodic_imported: int = 0
    core_seen: int = 0
    core_imported: int = 0
    skipped: int = 0
    errors: int = 0
    explicit_seen: int = 0
    explicit_imported: int = 0
    summaries_not_imported: int = 0
    probes_skipped: int = 0
    conversations_not_imported: int = 0


class LayoutError(RuntimeError):
    """The Redis data isn't in the layout the legacy memory engine writes."""


# What sentient/services/memory/engine.py (and services/memory.py) write.
_EXPECTED_TYPES = {EPISODIC_INDEX: "zset", CORE: "hash"}


def _decode(v):
    return v.decode("utf-8", "replace") if isinstance(v, (bytes, bytearray)) else v


def _check_layout(redis_client) -> None:
    wrong = []
    for key, want in _EXPECTED_TYPES.items():
        got = _decode(redis_client.type(key))
        if got not in (want, "none"):
            wrong.append(f"{key} is a {got}, expected a {want}")
    if wrong:
        raise LayoutError("; ".join(wrong) + " — nothing imported")


def _core_text(key: str, value) -> str:
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False)
    label = key.replace("_", " ").replace(".", " / ")
    return f"{label}: {value}"


def run(redis_client, store: MemoryStore, owner: str, *, dry_run: bool) -> Report:
    report = Report()
    who = people([owner])
    session = Session(id="legacy-redis-import", participants=who, started=0.0, last_active=0.0)
    _check_layout(redis_client)

    for raw_id in redis_client.zrange(EPISODIC_INDEX, 0, -1):
        mid = _decode(raw_id)
        report.episodic_seen += 1
        key = f"{EPISODIC}:{mid}"
        kind = _decode(redis_client.type(key))
        if kind != "hash":
            if kind == "none":
                report.skipped += 1
            else:
                report.errors += 1
                logger.warning("episodic %s is a %s, expected a hash", mid, kind)
            continue
        try:
            data = redis_client.hget(key, "interaction")
            if data is None:
                report.skipped += 1
                continue
            item = json.loads(_decode(data))
            text = str(item.get("user_msg") or "").strip()
            ts = float(item.get("timestamp") or 0.0)
            if not text or store.worth_remembering(text) <= 0:
                report.skipped += 1
                continue
            if not dry_run:
                store.remember(session, who[0], text, now=ts or None, origin=IMPORT)
            report.episodic_imported += 1
        except (ValueError, TypeError) as exc:
            report.errors += 1
            logger.warning("episodic %s unreadable: %s", mid, exc)

    for raw_key, raw_val in (redis_client.hgetall(CORE) or {}).items():
        report.core_seen += 1
        key = _decode(raw_key)
        try:
            value = json.loads(_decode(raw_val))
        except ValueError:
            value = _decode(raw_val)
        text = _core_text(key, value)
        if not dry_run:
            store.remember(session, who[0], text, importance=0.9, origin=IMPORT)
        report.core_imported += 1
    return report


# Test probes from ATHENA's acceptance runs (seen in nano-desktop's memory.db, 2026-12-13).
_PROBE = re.compile(r"^\s*(reply|repeat)\s+exactly\b|synthetic|\b(voice|integration|interruption|playback)\s+test\b",
                    re.IGNORECASE)


def _ro(path: Path) -> sqlite3.Connection:
    """Read-only and immutable: never creates -wal/-shm files next to the legacy database."""
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"{path} does not exist")
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)


def _need(db: sqlite3.Connection, tables: dict[str, set[str]], where: Path) -> None:
    wrong = []
    for table, cols in tables.items():
        have = {r[1] for r in db.execute(f'PRAGMA table_info("{table}")')}
        if not have:
            wrong.append(f"no table {table}")
        elif cols - have:
            wrong.append(f"{table} lacks {sorted(cols - have)}")
    if wrong:
        raise LayoutError(f"{where}: " + "; ".join(wrong) + " — nothing imported")


def _maybe_json(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _when(ts) -> float | None:
    try:
        return float(ts) if ts else None
    except (TypeError, ValueError):
        return None


def run_athena(memory_db: Path | None, explicit_db: Path | None, store: MemoryStore, owner: str,
               *, dry_run: bool, conversations: bool = False) -> Report:
    """Import ATHENA's SQLite memory (see the module docstring for what is and is not imported)."""
    report = Report()
    who = people([owner])
    session = Session(id="legacy-athena-import", participants=who, started=0.0, last_active=0.0)
    dbs = []
    if memory_db is not None:
        m = _ro(memory_db)
        dbs.append(m)
        _need(m, {"conversations": {"ts", "user_text"}, "facts": {"ts", "key", "value", "source"}}, memory_db)
    if explicit_db is not None:
        e = _ro(explicit_db)
        dbs.append(e)
        _need(e, {"records": {"key", "value", "status", "created_at"}}, explicit_db)
    try:
        if memory_db is not None and not conversations:
            report.conversations_not_imported = m.execute("SELECT count(*) FROM conversations").fetchone()[0]
        if memory_db is not None and conversations:
            for ts, text in m.execute("SELECT ts, user_text FROM conversations ORDER BY ts, rowid"):
                report.episodic_seen += 1
                text = str(text or "").strip()
                if _PROBE.search(text):
                    report.probes_skipped += 1
                    continue
                if not text or store.worth_remembering(text) <= 0:
                    report.skipped += 1
                    continue
                if not dry_run:
                    store.remember(session, who[0], text, now=_when(ts), origin=IMPORT)
                report.episodic_imported += 1
        if memory_db is not None:
            for key, value, source, ts in m.execute("SELECT key, value, source, ts FROM facts ORDER BY ts, rowid"):
                report.core_seen += 1
                if source not in ("explicit", "observed") or not key or value is None or str(value).strip() == "":
                    report.skipped += 1
                    continue
                text = _core_text(str(key), _maybe_json(value))
                if not dry_run:
                    store.remember(session, who[0], text, importance=0.9 if source == "explicit" else 0.5,
                                   now=_when(ts), origin=IMPORT)
                report.core_imported += 1
            if m.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='summaries'").fetchone():
                report.summaries_not_imported = m.execute("SELECT count(*) FROM summaries").fetchone()[0]
        if explicit_db is not None:
            for key, value, status, ts in e.execute(
                    "SELECT key, value, status, created_at FROM records ORDER BY created_at, rowid"):
                report.explicit_seen += 1
                if status != "active" or not key or value is None:
                    report.skipped += 1
                    continue
                if not dry_run:
                    store.remember(session, who[0], _core_text(str(key), _maybe_json(value)),
                                   importance=0.9, now=_when(ts), origin=IMPORT)
                report.explicit_imported += 1
    finally:
        for db in dbs:
            db.close()
    return report


def main(argv: list[str] | None = None) -> int:
    from sc.embed import MiniLMEncoder

    p = argparse.ArgumentParser(description="Import legacy memory (Redis or ATHENA SQLite) into sc-core")
    p.add_argument("--redis", default="redis://127.0.0.1:6379/0")
    p.add_argument("--athena-memory", type=Path, help="ATHENA's memory.db (conversations, facts)")
    p.add_argument("--athena-explicit", type=Path, help="ATHENA's explicit-memory-v1.sqlite3 (records)")
    p.add_argument("--athena-conversations", action="store_true",
                   help="also import what was said in ATHENA's conversation log (off: it is mostly commands)")
    p.add_argument("--owner", required=True, help="user id the legacy memories belong to, e.g. jack")
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    athena = args.athena_memory is not None or args.athena_explicit is not None

    settings = load_settings()
    client = None
    if not athena:
        import redis

        client = redis.Redis.from_url(args.redis, socket_connect_timeout=3)
        client.ping()
    store = MemoryStore(settings.db_path, MiniLMEncoder(models_dir=str(settings.models_dir) if settings.models_dir else None))
    try:
        before = store.stats()["memories"]
        if athena:
            report = run_athena(args.athena_memory, args.athena_explicit, store, args.owner, dry_run=args.dry_run,
                                conversations=args.athena_conversations)
        else:
            report = run(client, store, args.owner, dry_run=args.dry_run)
        after = store.stats()["memories"]
    except (LayoutError, FileNotFoundError, sqlite3.DatabaseError) as exc:
        print(f"legacy memory not recognised: {exc}", file=sys.stderr)
        return 2
    finally:
        store.close()
    mode = "DRY RUN — nothing written" if args.dry_run else "imported"
    extra = (f", explicit {report.explicit_imported}/{report.explicit_seen}, test probes skipped "
             f"{report.probes_skipped}, not imported: {report.summaries_not_imported} summaries, "
             f"{report.conversations_not_imported} conversation lines") if athena else ""
    print(f"{mode}: episodic {report.episodic_imported}/{report.episodic_seen}, "
          f"core {report.core_imported}/{report.core_seen}{extra}, skipped {report.skipped}, errors {report.errors}; "
          f"store memories {before} -> {after}")
    return 1 if report.errors else 0


if __name__ == "__main__":
    sys.exit(main())
