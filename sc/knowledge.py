"""Offline knowledge Cortana can look things up in, with the source named.

Three backends, each optional; whatever is present is searched and whatever isn't is skipped:

* **Vault**: text files under ``knowledge_dirs`` (the BLACKBOX vault, notes, manuals: .md .txt .html
  .htm .csv .json, plus .pdf when ``pypdf`` happens to be installed). They're cut into passages and
  indexed with SQLite FTS5 in their own database (``knowledge_db``), so sc.db and its backups stay
  small. Indexing runs on the idle lane, a batch of files at a time, and only re-reads changed files.
* **Kiwix**: a running ``kiwix-serve`` (``kiwix_url``) with Wikipedia or other ZIM files. Its
  full-text search page is read, then the top article's opening text.
* **libzim**: ZIM files listed in ``knowledge_zims`` when the ``libzim`` Python module is installed.

Nothing is downloaded or installed here. When no backend has anything, ``available`` is False and the
harness doesn't offer the lookup tool, so she says she can't check rather than pretending to.
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
import sqlite3
import threading
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger("sc.knowledge")

TEXT_SUFFIXES = {".md", ".txt", ".html", ".htm", ".csv", ".json", ".rst", ".org"}
PASSAGE_CHARS = 900
MAX_FILE_BYTES = 8 * 1024 * 1024

_SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    path TEXT PRIMARY KEY,
    mtime REAL NOT NULL,
    size INTEGER NOT NULL,
    title TEXT NOT NULL,
    indexed REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS passages (
    id INTEGER PRIMARY KEY,
    path TEXT NOT NULL,
    title TEXT NOT NULL,
    text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS passages_by_path ON passages(path);
"""
_FTS = "CREATE VIRTUAL TABLE IF NOT EXISTS passages_fts USING fts5(title, text, tokenize='porter unicode61')"

_STOP = frozenset({"the", "and", "what", "who", "was", "were", "for", "that", "this", "with", "about", "when",
                   "where", "how", "why", "does", "did", "tell", "look", "find", "info", "information",
                   "can", "you", "are", "is", "a", "an", "of", "in", "on", "up", "me", "please", "wikipedia"})


@dataclass(frozen=True)
class Passage:
    source: str      # "vault", "wikipedia (kiwix)", "zim"
    title: str
    text: str
    where: str       # file path or article path, for the citation


def _words(text: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9]{2,}", text.lower()) if w not in _STOP][:10]


def _fts(text: str) -> str:
    return " OR ".join(f'"{w}"' for w in _words(text))


def strip_html(raw: str) -> str:
    raw = re.sub(r"(?is)<(script|style|nav|header|footer|table|sup)[^>]*>.*?</\1>", " ", raw)
    raw = re.sub(r"(?s)<[^>]+>", " ", raw)
    return " ".join(html.unescape(raw).split())


def _read_text(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        try:
            from pypdf import PdfReader  # optional; not a dependency
        except ImportError:
            return ""
        try:
            return "\n".join((p.extract_text() or "") for p in PdfReader(str(path)).pages[:200])
        except Exception:  # noqa: BLE001 - a broken PDF must not stop the index
            return ""
    raw = path.read_text(encoding="utf-8", errors="replace")
    if suffix in (".html", ".htm"):
        return strip_html(raw)
    if suffix == ".json":
        try:
            return json.dumps(json.loads(raw), ensure_ascii=False, indent=0)[:400_000]
        except ValueError:
            return raw
    return raw


def passages_of(text: str, size: int = PASSAGE_CHARS) -> list[str]:
    """Cut on blank lines into passages of about ``size`` characters."""
    out: list[str] = []
    buf = ""
    for para in re.split(r"\n\s*\n", text):
        para = " ".join(para.split())
        if not para:
            continue
        while len(para) > size:
            out.append(((buf + " ") if buf else "") + para[:size])
            buf, para = "", para[size:]
        if len(buf) + len(para) + 1 > size and buf:
            out.append(buf)
            buf = para
        else:
            buf = f"{buf} {para}".strip()
    if buf:
        out.append(buf)
    return out


class Vault:
    """FTS5 index of local text files. Thread-safe."""

    def __init__(self, db_path: Path, dirs: tuple[Path, ...]):
        self.dirs = tuple(Path(d) for d in dirs)
        self.db_path = Path(db_path)
        self._lock = threading.RLock()
        self._db: sqlite3.Connection | None = None
        self.ok = False
        if not any(d.is_dir() for d in self.dirs):
            return
        try:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._db = sqlite3.connect(str(self.db_path), check_same_thread=False, isolation_level=None)
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.executescript(_SCHEMA)
            self._db.execute(_FTS)
            self.ok = True
            self.prune_outside()
        except (OSError, sqlite3.Error) as exc:
            logger.warning("vault index off: %s", exc)
            self._db = None

    def _inside(self, path: str) -> bool:
        for d in self.dirs:
            for root in {str(d), os.path.realpath(d)}:
                root = root.rstrip(os.sep)
                if path == root or path.startswith(root + os.sep):
                    return True
        return False

    def prune_outside(self) -> int:
        """Drop passages from folders that are no longer in the library (say BLACKBOX's vault taken out),
        straight away on start, so they can't be found while the idle-lane index catches up."""
        if self._db is None:
            return 0
        with self._lock:
            stale = [r[0] for r in self._db.execute("SELECT path FROM files UNION SELECT DISTINCT path FROM passages")
                     if not self._inside(r[0])]
            if not stale:
                return 0
            self._db.execute("BEGIN IMMEDIATE")
            try:
                for key in stale:
                    for (pid,) in self._db.execute("SELECT id FROM passages WHERE path=?", (key,)).fetchall():
                        self._db.execute("DELETE FROM passages_fts WHERE rowid=?", (pid,))
                    self._db.execute("DELETE FROM passages WHERE path=?", (key,))
                    self._db.execute("DELETE FROM files WHERE path=?", (key,))
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
        logger.info("library: dropped %d file(s) no longer in the library folders", len(stale))
        return len(stale)

    def count(self) -> int:
        if not self.ok:
            return 0
        with self._lock:
            return int(self._db.execute("SELECT COUNT(*) FROM passages").fetchone()[0])

    def _walk(self):
        for d in self.dirs:
            if not d.is_dir():
                continue
            for root, dirnames, files in os.walk(d):
                dirnames[:] = [x for x in dirnames if not x.startswith(".")]
                for name in files:
                    p = Path(root) / name
                    if p.suffix.lower() in TEXT_SUFFIXES or p.suffix.lower() == ".pdf":
                        yield p

    def index_some(self, budget_files: int = 200, budget_s: float = 20.0) -> dict[str, int]:
        """Index up to ``budget_files`` new or changed files; drop files that are gone."""
        done = {"indexed": 0, "removed": 0, "pending": 0}
        if not self.ok:
            return done
        started = time.monotonic()
        with self._lock:
            known = {r[0]: (r[1], r[2]) for r in self._db.execute("SELECT path, mtime, size FROM files")}
        seen: set[str] = set()
        for p in self._walk():
            key = str(p)
            seen.add(key)
            try:
                st = p.stat()
            except OSError:
                continue
            if st.st_size > MAX_FILE_BYTES or known.get(key) == (st.st_mtime, st.st_size):
                continue
            if done["indexed"] >= budget_files or time.monotonic() - started > budget_s:
                done["pending"] += 1
                continue
            try:
                text = _read_text(p)
            except OSError:
                continue
            title = p.stem.replace("_", " ").replace("-", " ")
            parts = passages_of(text)
            with self._lock:
                self._db.execute("BEGIN IMMEDIATE")
                try:
                    for (pid,) in self._db.execute("SELECT id FROM passages WHERE path=?", (key,)).fetchall():
                        self._db.execute("DELETE FROM passages_fts WHERE rowid=?", (pid,))
                    self._db.execute("DELETE FROM passages WHERE path=?", (key,))
                    for part in parts:
                        pid = self._db.execute("INSERT INTO passages(path, title, text) VALUES (?, ?, ?)",
                                               (key, title, part)).lastrowid
                        self._db.execute("INSERT INTO passages_fts(rowid, title, text) VALUES (?, ?, ?)",
                                         (pid, title, part))
                    self._db.execute("INSERT OR REPLACE INTO files VALUES (?, ?, ?, ?, ?)",
                                     (key, st.st_mtime, st.st_size, title, time.time()))
                    self._db.execute("COMMIT")
                except BaseException:
                    self._db.execute("ROLLBACK")
                    raise
            done["indexed"] += 1
        gone = [k for k in known if k not in seen]
        if gone and not done["pending"]:
            with self._lock:
                self._db.execute("BEGIN IMMEDIATE")
                for key in gone:
                    for (pid,) in self._db.execute("SELECT id FROM passages WHERE path=?", (key,)).fetchall():
                        self._db.execute("DELETE FROM passages_fts WHERE rowid=?", (pid,))
                    self._db.execute("DELETE FROM passages WHERE path=?", (key,))
                    self._db.execute("DELETE FROM files WHERE path=?", (key,))
                self._db.execute("COMMIT")
            done["removed"] = len(gone)
        return done

    def search(self, query: str, k: int = 3) -> list[Passage]:
        q = _fts(query)
        if not self.ok or not q:
            return []
        with self._lock:
            try:
                rows = self._db.execute(
                    "SELECT p.title, p.text, p.path FROM passages_fts f JOIN passages p ON p.id=f.rowid "
                    "WHERE passages_fts MATCH ? ORDER BY bm25(passages_fts, 4.0, 1.0) LIMIT ?", (q, k)).fetchall()
            except sqlite3.OperationalError:
                return []
        return [Passage("vault", r[0], r[1], r[2]) for r in rows]

    def close(self) -> None:
        with self._lock:
            if self._db is not None:
                self._db.close()
                self._db = None
                self.ok = False


class Kiwix:
    """kiwix-serve's full-text search, read over HTTP on the LAN or loopback."""

    def __init__(self, url: str, *, timeout_s: float = 4.0):
        self.url = url.rstrip("/")
        self.timeout_s = timeout_s
        self.ok = bool(self.url)

    def _get(self, path: str) -> str:
        import urllib.request

        with urllib.request.urlopen(self.url + path, timeout=self.timeout_s) as resp:
            return resp.read(2_000_000).decode("utf-8", errors="replace")

    @staticmethod
    def parse_results(page: str) -> list[tuple[str, str, str]]:
        """(href, title, snippet) from a kiwix-serve search results page."""
        out = []
        for m in re.finditer(r'<a[^>]+href="(/content/[^"#]+|/[^"#]+/A/[^"#]+)"[^>]*>(.*?)</a>(.*?)(?=<a[^>]+href="/|$)',
                             page, re.DOTALL):
            href, title, rest = m.group(1), strip_html(m.group(2)), m.group(3)
            cite = re.search(r"<cite>(.*?)</cite>", rest, re.DOTALL)
            snippet = strip_html(cite.group(1)) if cite else ""
            if title and not href.startswith("/skin"):
                out.append((html.unescape(href), title, snippet))
        return out

    def search(self, query: str, k: int = 2) -> list[Passage]:
        if not self.ok or not query.strip():
            return []
        try:
            page = self._get("/search?" + urllib.parse.urlencode({"pattern": query, "pageLength": 5}))
        except Exception as exc:  # noqa: BLE001 - down, refused, timed out: skip this backend
            logger.info("kiwix search failed: %s", exc)
            return []
        out = []
        for href, title, snippet in self.parse_results(page)[:k]:
            text = snippet
            try:
                body = strip_html(self._get(urllib.parse.quote(href, safe="/:%")))
                text = body[:PASSAGE_CHARS] or snippet
            except Exception as exc:  # noqa: BLE001 - keep the search snippet
                logger.info("kiwix article fetch failed: %s", exc)
            if text:
                out.append(Passage("Wikipedia (offline)", title, text, href))
        return out


class Zim:
    """ZIM files read directly with libzim, when it's installed."""

    def __init__(self, paths: tuple[Path, ...]):
        self.archives = []
        try:
            from libzim.reader import Archive  # optional; not a dependency
            from libzim.search import Query, Searcher
        except ImportError:
            self.ok = False
            return
        self._Query, self._Searcher = Query, Searcher
        for p in paths:
            try:
                if Path(p).is_file():
                    self.archives.append(Archive(str(p)))
            except Exception as exc:  # noqa: BLE001
                logger.warning("can't open ZIM %s: %s", p, exc)
        self.ok = bool(self.archives)

    def search(self, query: str, k: int = 2) -> list[Passage]:
        out: list[Passage] = []
        if not self.ok:
            return out
        for zim in self.archives:
            try:
                found = self._Searcher(zim).search(self._Query().set_query(query))
                for path in list(found.getResults(0, k)):
                    entry = zim.get_entry_by_path(path)
                    body = strip_html(bytes(entry.get_item().content).decode("utf-8", errors="replace"))
                    out.append(Passage("ZIM library", entry.title, body[:PASSAGE_CHARS], path))
            except Exception as exc:  # noqa: BLE001
                logger.info("zim search failed: %s", exc)
            if len(out) >= k:
                break
        return out[:k]


class Knowledge:
    def __init__(self, vault: Vault | None = None, kiwix: Kiwix | None = None, zim: Zim | None = None):
        self.vault = vault
        self.kiwix = kiwix
        self.zim = zim

    @classmethod
    def from_settings(cls, settings) -> Knowledge:
        dirs = tuple(Path(d) for d in getattr(settings, "knowledge_dirs", ()) or ())
        db = getattr(settings, "knowledge_db", None) or Path(settings.db_path).with_name("knowledge.db")
        vault = Vault(Path(db), dirs) if dirs else None
        url = getattr(settings, "kiwix_url", "") or ""
        kiwix = Kiwix(url) if url else None
        zims = tuple(Path(z) for z in getattr(settings, "knowledge_zims", ()) or ())
        zim = Zim(zims) if zims else None
        return cls(vault, kiwix, zim)

    @property
    def available(self) -> bool:
        return bool((self.vault and self.vault.ok and self.vault.count()) or (self.kiwix and self.kiwix.ok)
                    or (self.zim and self.zim.ok))

    def describe(self) -> str:
        parts = []
        if self.vault and self.vault.ok:
            parts.append(f"vault ({self.vault.count()} passages)")
        if self.kiwix and self.kiwix.ok:
            parts.append("Wikipedia via kiwix")
        if self.zim and self.zim.ok:
            parts.append(f"{len(self.zim.archives)} ZIM file(s)")
        return ", ".join(parts) or "none"

    def search_sync(self, query: str, k: int = 3) -> list[Passage]:
        found: list[Passage] = []
        for backend in (self.vault, self.zim, self.kiwix):
            if backend is not None and backend.ok:
                found.extend(backend.search(query, k=2))
        # Keep passages that share at least half the query's words, most shared first: a passage that only
        # shares "first" with "who was the first prime minister" is noise, and noise read as a source is worse
        # than nothing.
        words = set(_words(query))
        if not words:
            return []
        need = max(1, -(-len(words) // 2))

        def shared(p: Passage) -> int:
            return len(words & set(re.findall(r"[a-z0-9]{2,}", (p.title + " " + p.text).lower())))

        found = [p for p in found if shared(p) >= need]
        found.sort(key=lambda p: -shared(p))
        return found[:k]

    async def search(self, query: str, k: int = 3) -> list[Passage]:
        return await asyncio.to_thread(self.search_sync, query, k)

    def stats(self) -> dict:
        return {"backends": self.describe(), "available": self.available}
