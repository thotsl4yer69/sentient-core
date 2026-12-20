"""Movie/TV requests with follow-through (Phase 2): "download Dune Part Two".

Rules first, like ``sc/media.py`` and ``sc/speak.py``: download/get/grab/request plus a
title (optional year, "the new one", season for TV, room for the ready announcement).
Questions never download, and neither does anyone but the owner. What happens next is
code, not the model:

1. Already have it? Jellyfin is searched first; if it's there she offers to play it
   instead of downloading another copy.
2. Lookup in Radarr (movies) and/or Sonarr (series) over their REST v3 APIs, keys read
   from ``/etc/sc/radarr.key`` / ``sonarr.key`` (never logged, never in a prompt).
   Candidates are ranked in code (exact title, the year asked for, popularity); the
   model never picks from raw JSON.
3. Confirm first, every time. One clear candidate is echoed back (title, year, quality
   profile, root folder, size cap); close matches are offered as a short list. The
   confirmation is a pending action in SQLite (``sc/workspace.py``): the next
   yes/no/choice from the same person within five minutes resolves it, any other turn
   from that person cancels it, and it expires on its own. No confirmation, no download.
4. Add with the quality profile and root folder pinned in config. If they are left
   empty the first profile/root folder Radarr/Sonarr reports is used and logged loudly
   so it can be pinned in ``sc.toml``; they are never guessed per request beyond that.
   A hard size cap (default 25 GB) refuses a title whose known size is over it, and a
   download that turns out bigger than the cap once grabbed is reported plainly (she
   never deletes media; removing it in Radarr/Sonarr is Jack's click).
5. A persisted watch record is polled by :class:`RequestWatcher` beside the timer
   Clock (queue + item state, ~45 s with backoff, 24 h deadline). It survives
   sc-core restarts and sends exactly one terminal notice: ready, failed, stalled,
   too big, or deadline. Failure is never a silent retry with a different quality
   or title.
6. Ready means the file is in Radarr/Sonarr *and*, when ``requests_jellyfin_refresh``
   is on, Jellyfin has been asked to rescan and can actually find the title. Whether
   Radarr's library, Jellyfin-on-ATHENA's library and KEEP's Orin movie archive are
   the same files is unverified live, so the verify step is isolated behind that one
   config flag and its failure is announced honestly ("downloaded, but Jellyfin
   can't see it yet") instead of claiming "say play it" for something unplayable.
   The announcement goes through the Phase 1 speak guardrails (quiet hours, daily
   cap, presence) and falls back to a plain ``sc/cortana/notice`` notification.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
from dataclasses import dataclass
from pathlib import Path

import aiohttp

from sc.selfmodel import log_action
from sc.speak import room_for

log = logging.getLogger("sc.requests")

NOTICE_TOPIC = "sc/cortana/notice"   # same topic as sc/agency.py and the timer Clock
GB = 1_000_000_000
VERIFY_TIMEOUT_S = 1800.0            # downloaded but Jellyfin still can't see it after this: say so


class ArrError(RuntimeError):
    """Radarr/Sonarr said no, or didn't answer. The message never carries the key."""


class NotConfigured(RuntimeError):
    """Requests can't run yet; the message says what to set up, in plain words."""


# ── parsing ──────────────────────────────────────────────────────────────

_POLITE = re.compile(
    r"^(?:(?:hey|ok|okay|yo)[, ]+)?(?:cortana[, ]+)?"
    r"(?:(?:can|could|would|will) you\s+|please\s+)*",
    re.IGNORECASE,
)
_QUESTION = re.compile(
    r"^(?:is|are|was|were|what|whats|what's|which|who|whos|who's|why|how|when|where|does|did|has|have|do)\b",
    re.IGNORECASE,
)
_VERB = re.compile(
    r"^(?:download|grab|fetch|request|get|add)\s+(?:me\s+|us\s+)?(?P<rest>.+)$", re.IGNORECASE | re.DOTALL)
_STATUS = re.compile(
    r"^(?:how(?:'s| is) (?:the |my )?download(?:s|ing)?(?: going| doing)?|"
    r"(?:download|downloading) (?:status|progress)|"
    r"what(?:'s| is) downloading|anything downloading|"
    r"is (?P<title>.+?) (?:ready|downloaded|done|finished)(?: yet)?)$",
    re.IGNORECASE,
)
# "get" is a common verb; these are not titles. Confirmation still protects the rest.
_NOT_TITLE = re.compile(
    r"^(?:ready|up|out|in|on|off|going|started|rid of|back|home|there|here|it|that|this|them|"
    r"a |an |some |the (?:lights?|tv|telly|kettle|bins?|shopping|groceries|dinner|lunch|breakfast)\b|"
    r"me (?:a|an|some)\b)",
    re.IGNORECASE,
)
_ROOM_CLAUSE = re.compile(
    r"\b(?:and\s+)?(?:tell|announce|say)(?:\s+(?:me|us))?\s+(?:(?:in|to)\s+)?(?:the\s+)?"
    r"(?P<room>[a-z ]{3,20}?)(?:\s+when\b.*)?$",
    re.IGNORECASE,
)
_SEASON_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
                 "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12}
_SEASON = re.compile(r"\b(?:season|series)\s+(\d{1,2}|" + "|".join(_SEASON_WORDS) + r")\b", re.IGNORECASE)
_SXXEYY = re.compile(r"\bs(\d{1,2})e\d{1,3}\b", re.IGNORECASE)
_YEAR = re.compile(r"(?:\((\d{4})\)|\bfrom\s+(\d{4})\b|\b(\d{4})\s+(?:one|version|film|movie)\b|\s(\d{4})$)")


@dataclass
class MediaRequest:
    title: str
    kind: str = "either"        # movie | series | either (look in both, rank together)
    year: int | None = None
    season: int | None = None   # series only; None means latest season
    room: str = ""              # where to announce ready; "" means the default room
    new_one: bool = False       # "the new one": prefer the newest match


def _tidy_title(rest: str) -> tuple[str, str, int | None, int | None, str, bool]:
    """(title, kind hint, year, season, room, new_one) from the words after the verb."""
    t = " ".join(rest.split()).strip(" .!?")
    room = ""
    m = _ROOM_CLAUSE.search(t)
    if m and room_for(m.group("room")):
        room = room_for(m.group("room"))
        t = t[: m.start()].strip(" ,")
    t = re.sub(r"\s+(?:please|for me|when (?:it'?s|its) ready|and tell me when (?:it'?s|its) ready)$",
               "", t, flags=re.IGNORECASE).strip(" ,")
    kind = "either"
    m = re.match(r"^(?:the\s+)?(movie|film|show|series|tv show)\s+(.+)$", t, re.IGNORECASE)
    if m:
        kind = "movie" if m.group(1).lower() in ("movie", "film") else "series"
        t = m.group(2)
    t = re.sub(r"\s+(?:the\s+)?(movie|film)$", "", t, flags=re.IGNORECASE)
    if re.search(r"\b(?:tv show|show|series)$", t, re.IGNORECASE):
        kind = "series"
        t = re.sub(r"\s+(?:the\s+)?(?:tv show|show|series)$", "", t, flags=re.IGNORECASE)
    season = None
    m = _SXXEYY.search(t) or _SEASON.search(t)
    if m:
        raw = m.group(1).lower()
        season = int(raw) if raw.isdigit() else _SEASON_WORDS[raw]
        kind = "series"
        t = (t[: m.start()] + " " + t[m.end():]).strip(" ,")
        t = re.sub(r"^(?:the\s+)?(?:latest|newest|new)\s+", "", t, flags=re.IGNORECASE)
        t = re.sub(r"\s+of$", "", t, flags=re.IGNORECASE)
    elif re.match(r"^(?:the\s+)?(?:latest|newest|new)\s+season\s+of\s+", t, re.IGNORECASE):
        kind = "series"
        t = re.sub(r"^(?:the\s+)?(?:latest|newest|new)\s+season\s+of\s+", "", t, flags=re.IGNORECASE)
    new_one = bool(re.search(r"\bthe new one\b", t, re.IGNORECASE))
    t = re.sub(r"\s*\bthe new one\b", "", t, flags=re.IGNORECASE).strip(" ,")
    year = None
    m = _YEAR.search(t)
    if m:
        found = next(g for g in m.groups() if g)
        if 1900 <= int(found) <= 2100 and len((t[: m.start()] + t[m.end():]).strip(" ,()")) >= 2:
            year = int(found)
            t = (t[: m.start()] + " " + t[m.end():]).strip(" ,()")
    t = re.sub(r"^(?:the\s+)?(?:latest|newest)\s+", "", t, flags=re.IGNORECASE) if new_one else t
    title = " ".join(t.split()).strip(" ,\"'“”")
    return title, kind, year, season, room, new_one


def parse(text: str) -> MediaRequest | None:
    """A download request the words clearly ask for, or None.

    Questions never download ("can you download movies?" is a question about
    ability, "how do I download X" is a how-to), and neither do negations or
    pronoun titles ("download it" needs the model tool, which knows the context).
    """
    t = _POLITE.sub("", text.strip(), count=1).strip()
    if not t or _QUESTION.match(t) or re.match(r"^(?:don'?t|do not|never|stop)\b", t, re.IGNORECASE):
        return None
    if _STATUS.match(t.rstrip("?.!")):
        return None                     # a status ask; parse_status handles it
    m = _VERB.match(t)
    if not m:
        return None
    verb = t.split(None, 1)[0].lower()
    rest = m.group("rest").strip()
    if verb == "add":
        # "add X to Radarr/Sonarr/the library" only; "add milk to the list" is not this.
        m2 = re.match(r"^(?P<title>.+?)\s+to\s+(?:radarr|sonarr|the library|jellyfin)$", rest, re.IGNORECASE)
        if not m2:
            return None
        rest = m2.group("title")
        if "sonarr" in t.lower():
            rest = "the show " + rest
    if _NOT_TITLE.match(rest):
        return None
    title, kind, year, season, room, new_one = _tidy_title(rest)
    if len(title) < 2 or title.lower() in ("it", "that", "this", "something", "anything", "a movie",
                                           "a film", "a show", "movies", "films", "tv"):
        return None
    return MediaRequest(title=title, kind=kind, year=year, season=season, room=room, new_one=new_one)


def parse_status(text: str) -> str | None:
    """The title asked about, "" for downloads in general, or None if not a status ask."""
    t = _POLITE.sub("", text.strip(), count=1).strip().rstrip("?.!")
    m = _STATUS.match(t)
    if not m:
        return None
    title = (m.group("title") or "").strip()
    if title.lower() in ("the tv", "tv", "dinner", "lunch", "breakfast", "it", "that"):
        return None
    return title


def wants_request(text: str) -> bool:
    """Worth offering the request_media tool: the rules found a request or a status
    ask, or the words carry a download verb the rules couldn't title."""
    if parse(text) is not None or parse_status(text) is not None:
        return True
    t = _POLITE.sub("", text.strip(), count=1)
    if _QUESTION.match(t):
        return False
    if re.match(r"(?:can|could|would) you\b", text.strip(), re.IGNORECASE):
        # "can you download Dune?" is a polite ask (parse found it above);
        # "can you download movies?" is a capability question, not a request.
        return False
    return bool(re.search(r"\b(?:download|grab|fetch)\b\s+\S", t, re.IGNORECASE))


# ── answers to a pending confirmation ────────────────────────────────────

_YES = re.compile(r"^(?:yes|yeah|yep|yup|sure|ok|okay|go ahead|do it|add it|download it|please do|"
                  r"sounds good|that one|the first one|first one)[.! ]*$", re.IGNORECASE)
_NO = re.compile(r"^(?:no|nope|nah|don'?t|do not|cancel|stop|forget it|never ?mind|not that one|"
                 r"leave it|skip it)[.! ]*$", re.IGNORECASE)
_ORDINALS = {"first": 0, "second": 1, "third": 2, "1": 0, "2": 1, "3": 2,
             "one": 0, "two": 1, "three": 2}


def answer_kind(text: str) -> str:
    """'yes', 'no', 'choice' (names a year/ordinal/title) or '' (some other turn)."""
    t = " ".join(text.strip().split()).strip(" .!?")
    if _YES.match(t):
        return "yes"
    if _NO.match(t):
        return "no"
    if re.fullmatch(r"(?:the\s+)?.{0,40}?\b(?:19|20)\d{2}\b(?:\s+one)?", t, re.IGNORECASE) \
            or re.fullmatch(r"(?:the\s+)?(?:first|second|third|1|2|3)(?:\s+one)?", t, re.IGNORECASE):
        return "choice"
    return ""


# ── candidates and ranking ───────────────────────────────────────────────

def _norm(title: str) -> str:
    t = title.lower().replace("’", "'").replace("&", " and ")
    t = re.sub(r"[^a-z0-9' ]+", " ", t)
    return " ".join(t.split())


@dataclass
class Candidate:
    kind: str                   # movie | series
    title: str
    year: int | None
    raw: dict                   # the Radarr/Sonarr lookup record, kept for the add
    score: float = 0.0

    @property
    def arr_id(self) -> int:
        """Id in Radarr/Sonarr if it's already there, else 0."""
        try:
            return int(self.raw.get("id") or 0)
        except (TypeError, ValueError):
            return 0

    @property
    def has_file(self) -> bool:
        if self.kind == "movie":
            return bool(self.raw.get("hasFile")) or int(self.raw.get("sizeOnDisk") or 0) > 0
        stats = self.raw.get("statistics") or {}
        return int(stats.get("episodeFileCount") or 0) > 0

    @property
    def known_size(self) -> int:
        """Bytes, when Radarr/Sonarr reports a size; 0 means unknown until grabbed."""
        for key in ("sizeOnDisk", "size"):
            try:
                if int(self.raw.get(key) or 0) > 0:
                    return int(self.raw[key])
            except (TypeError, ValueError):
                pass
        return 0

    def label(self) -> str:
        return f"{self.title} ({self.year})" if self.year else self.title

    def seasons(self) -> list[int]:
        out = []
        for s in self.raw.get("seasons") or []:
            try:
                n = int(s.get("seasonNumber"))
            except (TypeError, ValueError, AttributeError):
                continue
            if n > 0:
                out.append(n)
        return sorted(out)

    def to_args(self) -> dict:
        return {"kind": self.kind, "title": self.title, "year": self.year, "raw": self.raw,
                "score": self.score}

    @classmethod
    def from_args(cls, args: dict) -> Candidate:
        return cls(kind=args["kind"], title=args["title"], year=args.get("year"),
                   raw=args.get("raw") or {}, score=float(args.get("score") or 0))


def rank(candidates: list[Candidate], req: MediaRequest) -> list[Candidate]:
    """Best first, in code: exact title, the year asked for, then popularity.
    The model never sees raw lookup JSON and never picks the title."""
    want = _norm(req.title)
    want_words = set(want.split())
    for c in candidates:
        have = _norm(c.title)
        score = 0.0
        if have == want:
            score += 100
        elif have.startswith(want) or want.startswith(have):
            score += 60
        elif want in have or have in want:
            score += 40
        words = set(have.split())
        if want_words and words:
            score += 30 * len(want_words & words) / max(len(want_words), len(words))
        if req.year and c.year:
            score += 50 if c.year == req.year else -40
        if req.new_one and c.year:
            score += min(30, max(0, c.year - 1980) / 2)
        try:
            score += min(15.0, math.log10(float(c.raw.get("popularity") or 0) + 1) * 5)
        except (TypeError, ValueError):
            pass
        if c.arr_id:
            score += 5
        c.score = round(score, 2)
    return sorted(candidates, key=lambda c: (-c.score, -(c.year or 0), c.title.lower()))


def _candidates(kind: str, rows: object) -> list[Candidate]:
    out = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or not row.get("title"):
            continue
        year = row.get("year")
        out.append(Candidate(kind=kind, title=str(row["title"]),
                             year=int(year) if str(year).isdigit() else None, raw=row))
    return out


# ── Radarr / Sonarr HTTP ─────────────────────────────────────────────────

class ArrClient:
    """One Radarr or Sonarr, REST v3. The key is read from its file, sent as the
    ``X-Api-Key`` header, and never logged or put in an error message."""

    def __init__(self, kind: str, url: str, key_path: str):
        self.kind = kind                # movie (Radarr) | series (Sonarr)
        self.name = "Radarr" if kind == "movie" else "Sonarr"
        self.url = (url or "").rstrip("/")
        self.key_path = key_path
        self._key: str | None = None

    def key(self) -> str:
        if self._key is None:
            try:
                self._key = Path(self.key_path).read_text(encoding="utf-8").strip()
            except OSError as exc:
                raise NotConfigured(
                    f"{self.name} isn't set up for me yet: I can't read its API key at "
                    f"{self.key_path} ({exc.strerror or exc}). Create the key in {self.name} "
                    f"(Settings → General → API Key), save it there with mode 0600, and ask again."
                ) from None
            if not self._key:
                self._key = None        # don't cache the empty file; a fixed key should just work
                raise NotConfigured(f"The {self.name} API key file {self.key_path} is empty, "
                                    "so nothing was downloaded.")
        return self._key

    def configured(self) -> bool:
        if not self.url:
            return False
        try:
            return bool(self.key())
        except NotConfigured:
            return False

    async def _call(self, method: str, path: str, *, params: dict | None = None,
                    body: dict | None = None) -> object:
        if not self.url:
            raise NotConfigured(f"{self.name} isn't set up for me yet (no URL in sc.toml), "
                                "so nothing was downloaded.")
        headers = {"X-Api-Key": self.key()}
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as http, \
                    http.request(method, self.url + path, params=params, json=body,
                                 headers=headers) as r:
                text = await r.text()
                if r.status >= 400:
                    detail = ""
                    try:
                        data = json.loads(text)
                        if isinstance(data, list) and data and isinstance(data[0], dict):
                            detail = str(data[0].get("errorMessage") or "")
                        elif isinstance(data, dict):
                            detail = str(data.get("message") or "")
                    except ValueError:
                        pass
                    raise ArrError(f"{self.name} refused that (HTTP {r.status})"
                                   + (f": {detail[:160]}" if detail else "") + ".")
                return json.loads(text) if text.strip() else {}
        except aiohttp.ClientError as exc:
            raise ArrError(f"{self.name} didn't answer at {self.url} ({type(exc).__name__}). "
                           "Is it running on the Orin?") from None
        except asyncio.TimeoutError:
            raise ArrError(f"{self.name} didn't answer in time at {self.url}.") from None

    async def lookup(self, term: str) -> list[Candidate]:
        path = "/api/v3/movie/lookup" if self.kind == "movie" else "/api/v3/series/lookup"
        return _candidates(self.kind, await self._call("GET", path, params={"term": term}))

    async def profiles(self) -> list[dict]:
        rows = await self._call("GET", "/api/v3/qualityprofile")
        return rows if isinstance(rows, list) else []

    async def root_folders(self) -> list[dict]:
        rows = await self._call("GET", "/api/v3/rootfolder")
        return rows if isinstance(rows, list) else []

    async def diskspace(self) -> list[dict]:
        rows = await self._call("GET", "/api/v3/diskspace")
        return rows if isinstance(rows, list) else []

    async def queue(self) -> list[dict]:
        data = await self._call("GET", "/api/v3/queue", params={"pageSize": "100", "page": "1"})
        if isinstance(data, dict):
            return data.get("records") or []
        return data if isinstance(data, list) else []

    async def item(self, arr_id: int) -> dict:
        path = f"/api/v3/movie/{arr_id}" if self.kind == "movie" else f"/api/v3/series/{arr_id}"
        data = await self._call("GET", path)
        return data if isinstance(data, dict) else {}

    async def episodes(self, series_id: int) -> list[dict]:
        rows = await self._call("GET", "/api/v3/episode", params={"seriesId": str(series_id)})
        return rows if isinstance(rows, list) else []

    async def add(self, payload: dict) -> dict:
        path = "/api/v3/movie" if self.kind == "movie" else "/api/v3/series"
        data = await self._call("POST", path, body=payload)
        return data if isinstance(data, dict) else {}

    async def search(self, arr_id: int) -> None:
        """Ask for a fresh release search for something already in the library."""
        body = ({"name": "MoviesSearch", "movieIds": [arr_id]} if self.kind == "movie"
                else {"name": "SeriesSearch", "seriesId": arr_id})
        await self._call("POST", "/api/v3/command", body=body)


# ── the service ──────────────────────────────────────────────────────────

@dataclass
class Outcome:
    note: str                       # what really happened, for the reply prompt
    ok: bool = False                # the ask was acted on (pending, added, offered)
    keep_pending: bool = False      # a re-ask: the confirmation stays live
    play_query: str = ""            # brain: play this from Jellyfin (already-have offer accepted)


@dataclass
class _Profile:
    profile_id: int
    name: str
    root: str
    discovered: bool = False        # not pinned in config; first one reported, logged

    def to_args(self) -> dict:
        return {"profile_id": self.profile_id, "name": self.name, "root": self.root,
                "discovered": self.discovered}

    @classmethod
    def from_args(cls, args: dict) -> _Profile:
        return cls(int(args["profile_id"]), str(args.get("name") or ""), str(args["root"]),
                   bool(args.get("discovered")))


class RequestService:
    """Owns the request flow. ``work``/``bus``/``home`` are attached by sc.core once
    the workspace and MQTT bus exist; without ``work`` there is nowhere to keep a
    pending confirmation or a watch, so she says requests aren't set up."""

    def __init__(self, settings, *, speaker=None, media_tools=None, jellyfin=None):
        self.settings = settings
        self.speaker = speaker              # sc.speak.Speaker, for ready-announcement guardrails
        self.media_tools = media_tools      # sc.media.MediaTools (Jellyfin + its HTTP session)
        self.jellyfin = jellyfin if jellyfin is not None else getattr(media_tools, "jellyfin", None)
        self.work = None                    # sc.workspace.WorkStore
        self.bus = None                     # sc.bus.Bus
        self.home = None                    # sc.home.HomeControl (catalog presence / speak script)
        self.clients: dict[str, ArrClient] = {}   # tests inject fakes here
        self._profiles: dict[str, _Profile] = {}
        self._http: aiohttp.ClientSession | None = None

    def attach(self, *, work=None, bus=None, home=None, jellyfin=None) -> None:
        self.work = work if work is not None else self.work
        self.bus = bus if bus is not None else self.bus
        self.home = home if home is not None else self.home
        if jellyfin is not None and self.jellyfin is None:
            self.jellyfin = jellyfin

    # -- config -------------------------------------------------------------
    @property
    def enabled(self) -> bool:
        return bool(getattr(self.settings, "requests", True))

    @property
    def owner(self) -> str:
        return str(getattr(self.settings, "requests_owner", "") or
                   getattr(self.settings, "mind_owner", "jack")).lower()

    @property
    def cap_bytes(self) -> int:
        return int(float(getattr(self.settings, "requests_max_size_gb", 25)) * GB)

    @property
    def cap_label(self) -> str:
        gb = float(getattr(self.settings, "requests_max_size_gb", 25))
        return f"{gb:g} GB"

    def client(self, kind: str) -> ArrClient:
        if kind not in self.clients:
            s = self.settings
            if kind == "movie":
                self.clients[kind] = ArrClient(kind, str(getattr(s, "radarr_url", "")),
                                               str(getattr(s, "radarr_key_path", "/etc/sc/radarr.key")))
            else:
                self.clients[kind] = ArrClient(kind, str(getattr(s, "sonarr_url", "")),
                                               str(getattr(s, "sonarr_key_path", "/etc/sc/sonarr.key")))
        return self.clients[kind]

    def configured(self, kind: str) -> bool:
        client = self.clients.get(kind)
        if client is not None and not isinstance(client, ArrClient):
            return True                     # a test fake
        return self.client(kind).configured()

    def configured_any(self) -> bool:
        return bool(self.enabled and self.work is not None
                    and (self.configured("movie") or self.configured("series")))

    def _room(self, room: str) -> str:
        return (room_for(room) or room_for(str(getattr(self.settings, "requests_room", "")))
                or getattr(self.speaker, "default_room", "lounge"))

    def _refusal(self, speaker: str) -> Outcome | None:
        if not self.enabled:
            return Outcome("Downloading is switched off (requests = false in sc.toml), "
                           "so nothing was downloaded.")
        if speaker.lower() != self.owner:
            return Outcome(f"Only {self.owner.capitalize()} can ask me to download things, "
                           "so nothing was downloaded.")
        if self.work is None:
            return Outcome("Movie/TV requests aren't set up yet (no workspace to keep the "
                           "confirmation and the download watch in), so nothing was downloaded.")
        return None

    # -- profile / root folder ----------------------------------------------
    async def _profile(self, kind: str) -> _Profile:
        if kind in self._profiles:
            return self._profiles[kind]
        s = self.settings
        client = self.client(kind)
        pinned_id = int(getattr(s, "radarr_quality_profile_id" if kind == "movie"
                                else "sonarr_quality_profile_id", 0) or 0)
        pinned_root = str(getattr(s, "radarr_root_folder" if kind == "movie"
                                  else "sonarr_root_folder", "") or "")
        profiles = await client.profiles()
        if pinned_id:
            match = next((p for p in profiles if int(p.get("id") or 0) == pinned_id), None)
            if match is None:
                raise NotConfigured(
                    f"The pinned {client.name} quality profile id {pinned_id} doesn't exist "
                    f"in {client.name} any more, so nothing was downloaded. Fix "
                    f"{'radarr' if kind == 'movie' else 'sonarr'}_quality_profile_id in sc.toml.")
            profile_id, name, discovered = pinned_id, str(match.get("name") or pinned_id), False
        elif profiles:
            first = profiles[0]
            profile_id, name, discovered = int(first["id"]), str(first.get("name") or first["id"]), True
        else:
            raise NotConfigured(f"{client.name} reports no quality profiles, so nothing was "
                                "downloaded. Set one up in "
                                f"{client.name} and pin its id in sc.toml.")
        if pinned_root:
            root = pinned_root
        else:
            roots = await client.root_folders()
            if not roots or not roots[0].get("path"):
                raise NotConfigured(f"{client.name} reports no root folder, so nothing was "
                                    f"downloaded. Add one in {client.name} and pin it in sc.toml.")
            root = str(roots[0]["path"])
            discovered = True
        profile = _Profile(profile_id, name, root, discovered)
        if discovered:
            log.warning("%s profile/root not pinned in sc.toml: using profile %s (%s) and root %s; "
                        "pin %s_quality_profile_id = %d and %s_root_folder = %r to make it explicit",
                        client.name, profile_id, name, root,
                        "radarr" if kind == "movie" else "sonarr", profile_id,
                        "radarr" if kind == "movie" else "sonarr", root)
        self._profiles[kind] = profile
        return profile

    async def _free_space(self, kind: str, root: str) -> int | None:
        """Free bytes on the disk holding ``root``, or None if it can't be told."""
        try:
            rows = await self.client(kind).diskspace()
        except (ArrError, NotConfigured) as exc:
            log.info("diskspace check skipped: %s", exc)
            return None
        best: tuple[int, int] | None = None     # (matched path length, free bytes)
        for row in rows:
            path = str(row.get("path") or "")
            try:
                free = int(row.get("freeSpace"))
            except (TypeError, ValueError):
                continue
            if (path and (root == path or root.startswith(path.rstrip("/") + "/"))
                    and (best is None or len(path) > best[0])):
                best = (len(path), free)
        return best[1] if best else None

    # -- Jellyfin already-have / verify --------------------------------------
    async def _jellyfin_http(self) -> aiohttp.ClientSession:
        if self.media_tools is not None:
            return await self.media_tools.http()
        if self._http is None or self._http.closed:
            self._http = aiohttp.ClientSession()
        return self._http

    async def _already_have(self, req: MediaRequest) -> tuple[str, str]:
        """(found label, problem) — one of them empty. A Jellyfin that doesn't answer
        is a problem to mention in the confirmation, not a reason to stop."""
        if self.jellyfin is None:
            return "", "I couldn't check Jellyfin first (it isn't set up for me)"
        try:
            found = await self.jellyfin.find(await self._jellyfin_http(), req.title)
        except Exception as exc:  # noqa: BLE001 - Jellyfin down must not block the request
            log.info("jellyfin already-have check failed: %s", exc)
            return "", "I couldn't check Jellyfin first (it didn't answer)"
        if found is None:
            return "", ""
        name = _norm(found.name)
        want = _norm(req.title)
        if name == want or name.startswith((want + " s", want + " ")):
            return found.name, ""
        return "", ""

    # -- start a request ------------------------------------------------------
    async def start(self, req: MediaRequest, speaker: str, *, now: float | None = None) -> Outcome:
        now = time.time() if now is None else now
        refused = self._refusal(speaker)
        if refused is not None:
            return refused
        have, jellyfin_problem = await self._already_have(req)
        if have:
            prompt = f"You already have {have} in Jellyfin. Want me to play it?"
            self.work.add_pending(speaker.lower(), "request_play",
                                  {"query": req.title, "label": have}, prompt,
                                  expires=now + self._expiry(), now=now)
            return Outcome(prompt + " (Nothing was downloaded. A yes plays it; anything else "
                           "leaves it.)", ok=True)
        kinds = [req.kind] if req.kind in ("movie", "series") else ["movie", "series"]
        found: list[Candidate] = []
        problems: list[str] = []
        for kind in kinds:
            try:
                found += await self.client(kind).lookup(req.title)
            except (ArrError, NotConfigured) as exc:
                problems.append(str(exc))
        if not found:
            if problems and len(problems) == len(kinds):
                return Outcome(" ".join(problems) + " Nothing was downloaded.")
            return Outcome(f"I couldn't find anything called '{req.title}'"
                           + (f" from {req.year}" if req.year else "")
                           + " in Radarr/Sonarr, so nothing was downloaded. "
                           "A different spelling or the year might help."
                           + (" " + " ".join(problems) if problems else ""))
        ranked = rank(found, req)
        top = ranked[0]
        if top.score < 40:
            return Outcome(f"Nothing in Radarr/Sonarr matches '{req.title}' closely enough "
                           f"(closest was {top.label()}), so nothing was downloaded.")
        if top.has_file:
            return Outcome(f"{top.label()} is already in "
                           f"{'Radarr' if top.kind == 'movie' else 'Sonarr'} with a file, "
                           "so nothing was downloaded. Say 'play it' and I'll try Jellyfin.",
                           ok=True)
        # Close matches (same title, different years is the classic) are offered, not guessed.
        close = [c for c in ranked[:3] if c.score >= top.score - 15 and c.score >= 40]
        ambiguous = len(close) > 1 and not (req.year and top.year == req.year
                                            and all(c.year != req.year for c in close[1:]))
        profiles: dict[str, _Profile] = {}
        try:
            for c in (close if ambiguous else [top]):
                if c.kind not in profiles:
                    profiles[c.kind] = await self._profile(c.kind)
        except (ArrError, NotConfigured) as exc:
            return Outcome(str(exc))
        for c in (close if ambiguous else [top]):
            if c.known_size > self.cap_bytes:
                return Outcome(f"{c.label()} is about {c.known_size / GB:.1f} GB, over the "
                               f"{self.cap_label} cap, so I won't download it. "
                               "Raise requests_max_size_gb in sc.toml if you want it anyway.")
        profile = profiles[top.kind]
        free = await self._free_space(top.kind, profile.root)
        if free is not None and free < 2 * GB:
            return Outcome(f"There's only {free / GB:.1f} GB free where {profile.root} lives, "
                           "so nothing was downloaded. Free some space first.")
        room = self._room(req.room)
        scope = self._scope(top, req.season)
        size_note = (f"about {top.known_size / GB:.1f} GB" if top.known_size
                     else f"exact size unknown until a release is found; hard cap {self.cap_label}")
        check_note = f" ({jellyfin_problem}.)" if jellyfin_problem else ""
        if ambiguous:
            lines = [f"{i + 1}. {c.label()}{' (show)' if c.kind == 'series' else ''}"
                     for i, c in enumerate(close)]
            prompt = (f"Which '{req.title}'? " + "; ".join(lines)
                      + f". Quality profile '{profile.name}' into {profile.root}, {size_note}. "
                      "Say the year or the number, or no to cancel.")
            args = {"candidates": [c.to_args() for c in close], "season": req.season, "room": room,
                    "profiles": {k: p.to_args() for k, p in profiles.items()}}
            self.work.add_pending(speaker.lower(), "request_choice", args, prompt,
                                  expires=now + self._expiry(), now=now)
            return Outcome(prompt + check_note + " Nothing is downloaded until you pick one.", ok=True)
        prompt = (f"{top.label()}{scope}, quality profile '{profile.name}' into {profile.root}, "
                  f"{size_note}. Add it?")
        args = {"candidate": top.to_args(), "season": req.season, "room": room,
                "profiles": {k: p.to_args() for k, p in profiles.items()}}
        self.work.add_pending(speaker.lower(), "request_confirm", args, prompt,
                              expires=now + self._expiry(), now=now)
        return Outcome(prompt + check_note + " Say yes to add it, no to cancel; "
                       "nothing is downloaded until you say yes.", ok=True)

    def _expiry(self) -> float:
        return float(getattr(self.settings, "requests_confirm_expiry_s", 300))

    def _scope(self, candidate: Candidate, season: int | None) -> str:
        if candidate.kind != "series":
            return ""
        if season:
            return f", season {season} only"
        seasons = candidate.seasons()
        return f", latest season ({seasons[-1]}) only" if seasons else ", latest season only"

    def _record(self, person: str, intent: str, result: str, *, now: float,
                actor: str = "rule", entity: str = "") -> None:
        """Actions row for a confirm resolution / watcher outcome (Phase 7).
        The initial request is logged by the task registry; these are the
        later turns and the terminal watch state it cannot see."""
        log_action(self.work, actor=actor, person=person, intent=intent,
                   task="request_media", entity=entity, result=result, now=now,
                   settings=self.settings)

    # -- pending-action resolution (before any other parsing, in sc/brain.py) --
    async def handle_turn(self, text: str, speaker: str, *, now: float | None = None) -> Outcome | None:
        """Resolve a live pending action from this person, or None to carry on with
        the turn as usual. A yes/no/choice resolves it; any other turn from the same
        person cancels it first and then proceeds. Another person's turn neither
        resolves nor cancels it."""
        now = time.time() if now is None else now
        if self.work is None or speaker.lower() != self.owner:
            return None
        pending = self.work.live_pending(speaker.lower(), now=now)
        if pending is None:
            expired = self.work.recently_expired_pending(speaker.lower(), now=now)
            if expired is not None and answer_kind(text):
                self.work.resolve_pending(expired.id, "expired-acknowledged", now=now)
                note = ("That confirmation had expired, so nothing was added. "
                        "Ask me to download it again if you still want it.")
                self._record(speaker, text, note, now=now)
                return Outcome(note)
            return None
        kind = answer_kind(text)
        if pending.task == "request_play":
            if kind == "yes":
                self.work.resolve_pending(pending.id, "yes", now=now)
                note = f"Playing {pending.args.get('label', 'it')} from Jellyfin."
                self._record(speaker, text, note, now=now)
                return Outcome(note, ok=True,
                               play_query=str(pending.args.get("query") or ""))
            if kind == "no":
                self.work.resolve_pending(pending.id, "no", now=now)
                note = "Okay, leaving it. Nothing was downloaded."
                self._record(speaker, text, note, now=now)
                return Outcome(note, ok=True)
            self.work.resolve_pending(pending.id, "cancelled", now=now)
            self._record(speaker, text, "Pending play offer cancelled by a different "
                                        "ask; nothing was downloaded.", now=now)
            return None
        if kind == "no":
            self.work.resolve_pending(pending.id, "no", now=now)
            note = "Okay, cancelled. Nothing was downloaded."
            self._record(speaker, text, note, now=now)
            return Outcome(note, ok=True)
        if pending.task == "request_confirm":
            if kind == "yes":
                candidate = Candidate.from_args(pending.args["candidate"])
                self.work.resolve_pending(pending.id, "yes", now=now)
                return await self._add(candidate, pending.args, speaker, now=now)
            if kind == "choice":
                return Outcome("That's the only match I found: " + pending.prompt
                               + " Say yes to add it, or no to cancel.", ok=True, keep_pending=True)
            self.work.resolve_pending(pending.id, "cancelled", now=now)
            self._record(speaker, text, "Pending download confirmation cancelled by a "
                                        "different ask; nothing was downloaded.", now=now)
            return None
        if pending.task == "request_choice":
            chosen = self._choose(pending.args.get("candidates") or [], text, kind)
            if chosen is not None:
                self.work.resolve_pending(pending.id, f"choice:{chosen.label()}", now=now)
                return await self._add(chosen, pending.args, speaker, now=now)
            if kind in ("yes", "choice"):
                return Outcome("Which one? " + pending.prompt, ok=True, keep_pending=True)
            self.work.resolve_pending(pending.id, "cancelled", now=now)
            self._record(speaker, text, "Pending download choice cancelled by a "
                                        "different ask; nothing was downloaded.", now=now)
            return None
        return None

    def _choose(self, raw_candidates: list[dict], text: str, kind: str) -> Candidate | None:
        candidates = [Candidate.from_args(c) for c in raw_candidates]
        t = " ".join(text.strip().split()).lower().strip(" .!?")
        year = re.search(r"\b((?:19|20)\d{2})\b", t)
        if year:
            match = [c for c in candidates if c.year == int(year.group(1))]
            return match[0] if len(match) == 1 else None
        ordinal = re.fullmatch(r"(?:the\s+)?(first|second|third|1|2|3|one|two|three)(?:\s+one)?", t)
        if ordinal:
            idx = _ORDINALS[ordinal.group(1)]
            return candidates[idx] if idx < len(candidates) else None
        named = [c for c in candidates if _norm(c.title) and _norm(c.title) in _norm(t)]
        return named[0] if len(named) == 1 else None

    # -- add + watch ------------------------------------------------------------
    async def _add(self, candidate: Candidate, args: dict, speaker: str, *, now: float) -> Outcome:
        outcome = await self._add_inner(candidate, args, speaker, now=now)
        self._record(speaker, f"confirmed download of {candidate.label()}",
                     outcome.note, now=now)
        return outcome

    async def _add_inner(self, candidate: Candidate, args: dict, speaker: str, *,
                         now: float) -> Outcome:
        season = args.get("season")
        room = str(args.get("room") or self._room(""))
        client = self.client(candidate.kind)
        try:
            profile = _Profile.from_args((args.get("profiles") or {})[candidate.kind])
        except (KeyError, TypeError, ValueError):
            try:
                profile = await self._profile(candidate.kind)
            except (ArrError, NotConfigured) as exc:
                return Outcome(str(exc))
        if candidate.known_size > self.cap_bytes:
            return Outcome(f"{candidate.label()} is about {candidate.known_size / GB:.1f} GB, over "
                           f"the {self.cap_label} cap, so I didn't add it.")
        arr_id = candidate.arr_id
        already = bool(arr_id)
        try:
            if already:
                item = await client.item(arr_id)
                if Candidate(candidate.kind, candidate.title, candidate.year, item).has_file:
                    return Outcome(f"{candidate.label()} is already in {client.name} with a file, "
                                   "so nothing was downloaded.", ok=True)
                await client.search(arr_id)
            else:
                added = await client.add(self._payload(candidate, profile, season))
                arr_id = int(added.get("id") or 0)
                if not arr_id:
                    return Outcome(f"{client.name} accepted {candidate.label()} but didn't return "
                                   "an id, so I can't watch it. Check "
                                   f"{client.name} to see whether it's downloading.")
        except (ArrError, NotConfigured) as exc:
            return Outcome(f"{exc} Nothing was added; I won't retry with a different title or quality.")
        watch_season = season
        if candidate.kind == "series" and not watch_season:
            seasons = candidate.seasons()
            watch_season = seasons[-1] if seasons else None
        deadline = now + float(getattr(self.settings, "requests_deadline_h", 24)) * 3600
        watch_id = self.work.add_watch(
            owner=speaker.lower(), kind=candidate.kind, arr_id=arr_id, title=candidate.title,
            year=candidate.year, season=watch_season, room=room, now=now, deadline=deadline,
            next_check=now + self._poll_s())
        scope = self._scope(candidate, season)
        verb = f"already in {client.name}; I asked it to search again" if already \
            else f"added to {client.name} and searching"
        log.info("request watch %s: %s %s (arr id %s, room %s)", watch_id, candidate.kind,
                 candidate.label(), arr_id, room)
        deadline_h = float(getattr(self.settings, "requests_deadline_h", 24))
        return Outcome(f"Done: {candidate.label()}{scope} {verb}. I'll tell you in the {room} "
                       f"when it's ready, or if it fails. (Watching for up to {deadline_h:g} hours.)",
                       ok=True)

    def _payload(self, candidate: Candidate, profile: _Profile, season: int | None) -> dict:
        raw = candidate.raw
        if candidate.kind == "movie":
            return {"title": candidate.title, "tmdbId": raw.get("tmdbId"), "year": candidate.year,
                    "qualityProfileId": profile.profile_id, "rootFolderPath": profile.root,
                    "monitored": True,
                    "addOptions": {"searchForMovie": True}}
        # Explicit season: pin monitored flags per season. Latest season: omit the
        # seasons array so Sonarr's monitor=latestSeason decides on its own.
        seasons = []
        for entry in (raw.get("seasons") or []) if season else []:
            try:
                number = int(entry.get("seasonNumber"))
            except (TypeError, ValueError, AttributeError):
                continue
            seasons.append({"seasonNumber": number,
                            "monitored": bool(season and number == season)})
        payload = {"title": candidate.title, "tvdbId": raw.get("tvdbId"),
                   "qualityProfileId": profile.profile_id, "rootFolderPath": profile.root,
                   "monitored": True, "seasonFolder": True,
                   "addOptions": {"searchForMissingEpisodes": True,
                                  "monitor": "skip" if season else "latestSeason"}}
        if seasons:
            payload["seasons"] = seasons
        return payload

    def _poll_s(self) -> float:
        return float(getattr(self.settings, "requests_poll_s", 45))

    # -- status -----------------------------------------------------------------
    def status(self, speaker: str, *, now: float | None = None) -> Outcome:
        now = time.time() if now is None else now
        refused = self._refusal(speaker)
        if refused is not None:
            return refused
        watches = self.work.live_watches(speaker.lower())
        if not watches:
            return Outcome("Nothing is downloading right now.", ok=True)
        lines = []
        for w in watches:
            progress = f", {w.progress:.0%} downloaded" if w.progress else ""
            lines.append(f"{w.label()}: {w.state}{progress}")
        return Outcome("Downloading: " + "; ".join(lines) + ".", ok=True)

    # -- the watcher --------------------------------------------------------------
    async def poll_once(self, *, now: float | None = None) -> list[str]:
        """Check every due watch once; returns the terminal notices sent (tests).
        Plain code, no model calls; a watch that isn't due costs one indexed query."""
        now = time.time() if now is None else now
        if self.work is None or not self.enabled:
            return []
        sent: list[str] = []
        for watch in self.work.due_watches(now=now):
            try:
                note = await self._poll_watch(watch, now=now)
            except Exception:               # one bad watch must not stop the others
                log.exception("request watch %s poll failed", watch.id)
                note = None
            if note:
                sent.append(note)
        return sent

    async def _poll_watch(self, watch, *, now: float) -> str | None:
        client = self.client(watch.kind)
        try:
            item = await client.item(watch.arr_id)
            queue = await client.queue()
            episodes = await client.episodes(watch.arr_id) if watch.kind == "series" else []
        except (ArrError, NotConfigured) as exc:
            failures = watch.failures + 1
            backoff = min(300.0, self._poll_s() * (2 ** min(failures, 3)))
            self.work.update_watch(watch.id, state=watch.state, failures=failures,
                                   next_check=now + backoff, last_check=now)
            log.info("request watch %s: %s (failure %d, retry in %.0fs)",
                     watch.id, exc, failures, backoff)
            if now >= watch.deadline:
                return self._terminal(watch, "deadline",
                                      f"{watch.label()} still isn't ready after "
                                      f"{float(getattr(self.settings, 'requests_deadline_h', 24)):g} hours "
                                      f"and {client.name} isn't answering ({exc}), so I've stopped "
                                      "watching it. It may still arrive; check "
                                      f"{client.name}.", now=now)
            return None
        record = self._queue_record(queue, watch)
        size = int((record or {}).get("size") or 0)
        if size > self.cap_bytes:
            return self._terminal(watch, "too_big",
                                  f"{watch.label()} turned out to be {size / GB:.1f} GB, over the "
                                  f"{self.cap_label} cap. I haven't deleted anything (I never do); "
                                  f"remove it in {client.name} if you don't want it that big.",
                                  now=now)
        if self._ready(watch, item, episodes):
            return await self._ready_flow(watch, now=now)
        failed = self._queue_failure(record)
        warn_polls = watch.warn_polls + 1 if failed else 0
        progress = self._progress(record)
        state = "downloading" if record else "searching"
        if failed and warn_polls >= 4:
            return self._terminal(watch, "failed",
                                  f"{watch.label()} failed to download: {failed} "
                                  "I haven't retried with a different quality or title. "
                                  f"Say 'download {watch.title}' to try again, or check {client.name}.",
                                  now=now)
        stall_since = watch.stall_since
        if record and progress > (watch.progress or 0) + 0.001 or record and stall_since is None:
            stall_since = now
        stall_h = float(getattr(self.settings, "requests_stall_h", 6))
        if record and stall_since and now - stall_since > stall_h * 3600 and progress < 1:
            return self._terminal(watch, "stalled",
                                  f"{watch.label()} has been stuck at {progress:.0%} for over "
                                  f"{stall_h:g} hours, so I've stopped watching it. "
                                  f"Check {client.name}/Transmission; I haven't changed anything.",
                                  now=now)
        if now >= watch.deadline:
            where = (f"still downloading ({progress:.0%})" if record
                     else "no release found yet")
            return self._terminal(watch, "deadline",
                                  f"{watch.label()} isn't ready after "
                                  f"{float(getattr(self.settings, 'requests_deadline_h', 24)):g} hours "
                                  f"({where}), so I've stopped watching it. "
                                  f"It may still arrive; check {client.name}.", now=now)
        age = now - watch.created
        delay = self._poll_s() if (record or age < 900) else 300.0
        self.work.update_watch(watch.id, state=state, progress=progress, size_bytes=size or None,
                               failures=0, warn_polls=warn_polls, stall_since=stall_since,
                               next_check=now + delay, last_check=now)
        return None

    def _queue_record(self, queue: list[dict], watch) -> dict | None:
        key = "movieId" if watch.kind == "movie" else "seriesId"
        records = [r for r in queue if int(r.get(key) or 0) == watch.arr_id]
        if not records:
            return None
        if watch.kind == "series" and watch.season:
            seasonal = [r for r in records
                        if int((r.get("episode") or {}).get("seasonNumber") or
                               r.get("seasonNumber") or 0) == watch.season]
            records = seasonal or records
        return max(records, key=lambda r: int(r.get("size") or 0))

    @staticmethod
    def _progress(record: dict | None) -> float:
        if not record:
            return 0.0
        size = float(record.get("size") or 0)
        left = float(record.get("sizeleft") or 0)
        return max(0.0, min(1.0, 1 - left / size)) if size > 0 else 0.0

    @staticmethod
    def _queue_failure(record: dict | None) -> str:
        if not record:
            return ""
        status = str(record.get("status") or "").lower()
        tracked = str(record.get("trackedDownloadStatus") or "").lower()
        state = str(record.get("trackedDownloadState") or "").lower()
        if status != "failed" and tracked != "error" and state not in ("downloadfailed", "importfailed"):
            return ""
        messages = []
        for entry in record.get("statusMessages") or []:
            if isinstance(entry, dict):
                messages += [str(m) for m in entry.get("messages") or []]
                if entry.get("title"):
                    messages.append(str(entry["title"]))
        detail = "; ".join(messages)[:200]
        return detail or f"the download client reported {state or status or tracked}."

    def _ready(self, watch, item: dict, episodes: list[dict]) -> bool:
        if watch.kind == "movie":
            return bool(item.get("hasFile")) or int(item.get("sizeOnDisk") or 0) > 0
        for ep in episodes:
            if watch.season and int(ep.get("seasonNumber") or 0) != watch.season:
                continue
            if int(ep.get("episodeFileId") or 0) > 0:
                return True
        if not episodes:                    # episodes endpoint empty: fall back to the count
            stats = item.get("statistics") or {}
            return int(stats.get("episodeFileCount") or 0) > 0
        return False

    async def _ready_flow(self, watch, *, now: float) -> str | None:
        """Downloaded. With Jellyfin refresh/verify on, ready also means Jellyfin can
        find it; until then the watch sits in 'verifying' and says nothing."""
        refresh = bool(getattr(self.settings, "requests_jellyfin_refresh", True))
        scope = f" season {watch.season}" if watch.kind == "series" and watch.season else ""
        first = "First episode of " if watch.kind == "series" else ""
        if not refresh or self.jellyfin is None:
            why = "" if not refresh else " (Jellyfin isn't set up for me, so I couldn't check it can play it.)"
            return self._terminal(watch, "ready",
                                  f"{first}{watch.label()}{scope} has downloaded and is ready.{why} "
                                  "Say 'play it' and I'll put it on the TV.", now=now)
        verify_since = watch.verify_since or now
        try:
            await self.jellyfin.refresh(await self._jellyfin_http())
            found = await self.jellyfin.find(await self._jellyfin_http(), watch.title)
        except Exception as exc:  # noqa: BLE001 - Jellyfin down must not block verification
            log.info("jellyfin refresh/verify for watch %s failed: %s", watch.id, exc)
            found = None
        if found is not None and _norm(found.name).startswith(_norm(watch.title)):
            return self._terminal(watch, "ready",
                                  f"{first}{watch.label()}{scope} is ready in Jellyfin. "
                                  "Say 'play it' and I'll put it on the TV.", now=now)
        if now - verify_since > VERIFY_TIMEOUT_S:
            return self._terminal(watch, "ready_unverified",
                                  f"{first}{watch.label()}{scope} has downloaded, but Jellyfin "
                                  "still can't see it after a rescan, so I can't promise 'play it' "
                                  "will work. The download folder and Jellyfin's library may not "
                                  "be the same files; check Jellyfin on ATHENA.", now=now)
        self.work.update_watch(watch.id, state="verifying", progress=1.0, failures=0,
                               verify_since=verify_since, next_check=now + 60, last_check=now)
        return None

    def _terminal(self, watch, state: str, text: str, *, now: float) -> str | None:
        """Exactly one terminal notice per watch, claimed in SQLite before publishing
        so a restart (or two polls racing) can't send it twice."""
        if not self.work.claim_watch_notice(watch.id, state=state, result=text, now=now):
            return None
        fields: dict = {"kind": "download_ready" if state.startswith("ready") else "download_failed",
                        "owner": watch.owner, "room": watch.room, "priority": "normal",
                        "speak": False, "watch": watch.id, "state": state}
        speaker = self.speaker
        if speaker is not None:
            presence = None
            catalog = self.home.catalog if self.home is not None else None
            if catalog is not None:
                # Stale presence is unknown (Phase 6): unknown allows, so a
                # dead Home Assistant can't mute ready announcements forever.
                stale_s = float(getattr(self.settings, "presence_stale_s", 300.0)) \
                    if getattr(self, "settings", None) is not None else 300.0
                presence = (getattr(catalog, "anyone_home", None)
                            if now - float(getattr(catalog, "ts", 0) or 0) <= stale_s else None)
            request, refused = speaker.proactive_decision(text, now=now, presence=presence,
                                                          room=watch.room)
            from sc.speak import SCRIPT as SPEAK_SCRIPT

            if catalog is None or not any(i.id == SPEAK_SCRIPT for i in catalog.of("script")):
                refused = refused or "speaking isn't set up in Home Assistant yet"
            if not refused:
                speaker.record_notice(request, now=now)
            fields.update(speaker.notice_fields(request, speak=not refused, reason=refused))
            fields["kind"] = "download_ready" if state.startswith("ready") else "download_failed"
            fields["owner"] = watch.owner
        if self.bus is not None:
            payload = json.dumps({"text": text, "ts": now, "by": "cortana", **fields})
            self.bus.publish(NOTICE_TOPIC, payload, retain=False)
        else:
            log.warning("request watch %s finished but no MQTT bus for the notice: %s", watch.id, text)
        try:
            self.work.add_note(watch.owner, f"Download {state}: {text}", source="download", now=now)
        except Exception:
            log.exception("could not note download outcome for watch %s", watch.id)
        self._record(watch.owner, f"download watch for {watch.label()}",
                     text, now=now, actor="watcher", entity=f"watch:{watch.id}")
        log.info("request watch %s %s: %s", watch.id, state, text)
        return text

    async def close(self) -> None:
        if self._http is not None and not self._http.closed:
            await self._http.close()


class RequestWatcher:
    """Polls download watches beside the timer Clock. Code only, no model; the
    interval is the configured poll (~45 s) and each watch backs off on its own
    next_check, so an idle house costs one indexed query per interval."""

    def __init__(self, service: RequestService, *, clock=time.time):
        self.service = service
        self.clock = clock
        self._stop = asyncio.Event()

    async def run(self) -> None:
        while not self._stop.is_set():
            try:
                await self.service.poll_once(now=self.clock())
            except Exception:
                log.exception("request watcher failed")
            try:
                await asyncio.wait_for(self._stop.wait(), max(5.0, self.service._poll_s()))
            except asyncio.TimeoutError:
                pass

    def stop(self) -> None:
        self._stop.set()
