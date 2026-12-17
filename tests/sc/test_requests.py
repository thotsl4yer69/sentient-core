"""Movie/TV requests (sc/requests.py): parse, rank, confirm, add, watch, announce.

No Radarr/Sonarr/Jellyfin: a fake Arr stands in for the HTTP client, and one test
runs the real ArrClient against a fake Arr HTTP server on loopback. The workspace
is the real SQLite store in a temp dir, so pending actions and watches are tested
across a reopen (restart) too.
"""

from __future__ import annotations

import json
import socket
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from aiohttp import web

from sc import requests as rq
from sc.config import Settings
from sc.harness import direct, route
from sc.media import Found, from_route
from sc.memory import MemoryStore
from sc.memory_gate import UNKNOWN, accept, clean_origin
from sc.requests import ArrClient, Candidate, MediaRequest, RequestService, parse, parse_status
from sc.speak import Speaker
from sc.tools import ToolContext, registry
from sc.workspace import WorkStore

from .test_mind import BagEncoder

TZ = ZoneInfo("Australia/Melbourne")
NOON = datetime(2026, 12, 17, 12, 0, tzinfo=TZ).timestamp()
GB = 1_000_000_000


def movie(title, year, **raw):
    return Candidate("movie", title, year, {"title": title, "year": year, "tmdbId": raw.pop("tmdbId", 1),
                                            **raw})


def series(title, year, **raw):
    raw.setdefault("seasons", [{"seasonNumber": 1}, {"seasonNumber": 2}])
    return Candidate("series", title, year, {"title": title, "year": year, "tvdbId": raw.pop("tvdbId", 7),
                                             **raw})


class FakeArr:
    """Radarr/Sonarr as the service sees it; tests script lookup/queue/item state."""

    def __init__(self, kind, candidates=()):
        self.kind = kind
        self.name = "Radarr" if kind == "movie" else "Sonarr"
        self.candidates = list(candidates)
        self.added: list[dict] = []
        self.searched: list[int] = []
        self.queue_rows: list[dict] = []
        self.item_row: dict = {}
        self.episode_rows: list[dict] = []
        self.free = 500 * GB
        self.next_id = 42

    async def lookup(self, term):
        return [Candidate(c.kind, c.title, c.year, dict(c.raw)) for c in self.candidates]

    async def profiles(self):
        return [{"id": 4, "name": "HD-1080p"}, {"id": 5, "name": "Ultra-HD"}]

    async def root_folders(self):
        return [{"path": "/movies" if self.kind == "movie" else "/tv"}]

    async def diskspace(self):
        return [{"path": "/", "freeSpace": self.free}]

    async def queue(self):
        return self.queue_rows

    async def item(self, arr_id):
        return self.item_row

    async def episodes(self, series_id):
        return self.episode_rows

    async def add(self, payload):
        self.added.append(payload)
        return {"id": self.next_id, **payload}

    async def search(self, arr_id):
        self.searched.append(arr_id)


class FakeJellyfin:
    def __init__(self, found=None):
        self.found = found              # Found | None, returned for every title
        self.refreshes = 0
        self.searched: list[str] = []

    async def find(self, http, query):
        self.searched.append(query)
        return self.found

    async def refresh(self, http):
        self.refreshes += 1


class FakeBus:
    def __init__(self):
        self.sent: list[tuple[str, dict]] = []

    def publish(self, topic, payload, retain=False):
        self.sent.append((topic, json.loads(payload)))
        return True

    def notices(self):
        return [data for topic, data in self.sent if topic == "sc/cortana/notice"]


def make_service(tmp_path, *, movies=(), shows=(), jellyfin=None, bus=None, speaker=None, **over):
    settings = replace(Settings(), db_path=tmp_path / "sc.db", **over)
    store = MemoryStore(settings.db_path, BagEncoder())
    work = WorkStore(store)
    service = RequestService(settings, speaker=speaker, jellyfin=jellyfin or FakeJellyfin())
    service.attach(work=work, bus=bus or FakeBus())
    service.clients = {"movie": FakeArr("movie", movies), "series": FakeArr("series", shows)}
    return service, work, store


# ── parsing ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text,title,kind,year,season", [
    ("download Dune Part Two", "Dune Part Two", "either", None, None),
    ("Cortana, can you download Dune: Part Two (2024)?", "Dune: Part Two", "either", 2024, None),
    ("grab the movie Heat from 1995", "Heat", "movie", 1995, None),
    ("get me Severance season 2", "Severance", "series", None, 2),
    ("download the latest season of Severance", "Severance", "series", None, None),
    ("download Severance s02e03", "Severance", "series", None, 2),
    ("add Heat to Radarr", "Heat", "either", None, None),
    ("add Severance to Sonarr", "Severance", "series", None, None),
    ("request the show Bluey", "Bluey", "series", None, None),
])
def test_parse(text, title, kind, year, season):
    req = parse(text)
    assert req is not None, text
    assert (req.title, req.kind, req.year, req.season) == (title, kind, year, season)


@pytest.mark.parametrize("text", [
    "can you download movies?",
    "how do I download Dune?",
    "what's downloading?",
    "don't download Dune",
    "download it",
    "get ready for dinner",
    "get me a beer",
    "add milk to the shopping list",
    "play Dune",
    "tell me a joke",
])
def test_parse_never_downloads(text):
    assert parse(text) is None, text


def test_parse_room_and_new_one():
    req = parse("download Dune and tell the bathroom when it's ready")
    assert req is not None and req.title == "Dune" and req.room == "bathroom"
    req = parse("download the new one, Dune")
    assert req is not None  # title cleanup keeps it a request; ranking prefers newest
    assert parse_status("how's the download going?") == ""
    assert parse_status("is Dune ready yet?") == "Dune"
    assert parse_status("what's the weather?") is None


def test_route_and_direct():
    assert route("download Dune Part Two")[0] == "request"
    assert "request" not in route("can you download movies?")
    calls = direct("download Heat (1995)", ["request"], datetime.fromtimestamp(NOON, TZ))
    assert calls and calls[0].tool == "request_media"
    assert calls[0].args["title"] == "Heat" and calls[0].args["year"] == 1995


def test_media_router_request():
    call = from_route(json.dumps({"tool": "request", "query": "Dune Part Two", "where": "lounge"}))
    assert call is not None and call.tool == "request" and call.query == "Dune Part Two"


def test_origin_fails_closed():
    assert clean_origin(None) == UNKNOWN
    assert clean_origin("evil") == UNKNOWN
    assert clean_origin("owner") == "owner" and clean_origin("TEST ") == "test"
    assert not accept(UNKNOWN) and not accept(None) and not accept("evil")
    assert accept("owner") and accept("ha_assist")


# ── ranking ──────────────────────────────────────────────────────────────

def test_ranking_exact_year_popularity():
    heat95 = movie("Heat", 1995, popularity=40)
    heat86 = movie("Heat", 1986, popularity=1)
    heath = movie("Heath Ledger Story", 2017, popularity=5)
    ranked = rq.rank([heat86, heath, heat95], MediaRequest("Heat", year=1995))
    assert [c.year for c in ranked[:2]] == [1995, 1986]
    ranked = rq.rank([movie("Dune", 1984), movie("Dune", 2021)], MediaRequest("Dune", new_one=True))
    assert ranked[0].year == 2021


# ── start: already-have, confirm, choices, refusals ─────────────────────

async def test_already_have_offers_play_no_download(tmp_path):
    jellyfin = FakeJellyfin(Found("1", "Dune: Part Two", "Movie", "mkv"))
    service, _work, _ = make_service(tmp_path, movies=[movie("Dune: Part Two", 2024)],
                                    jellyfin=jellyfin)
    out = await service.start(parse("download Dune: Part Two"), "jack", now=NOON)
    assert out.ok and "already have" in out.note and "play it" in out.note
    assert service.clients["movie"].added == []
    yes = await service.handle_turn("yes", "jack", now=NOON + 10)
    assert yes is not None and yes.play_query == "Dune: Part Two"


async def test_confirm_yes_adds_and_watches(tmp_path):
    service, work, _ = make_service(tmp_path, movies=[movie("Dune: Part Two", 2024, tmdbId=693134)])
    out = await service.start(parse("download Dune Part Two"), "jack", now=NOON)
    assert out.ok and "Dune: Part Two (2024)" in out.note and "Add it?" in out.note
    assert "HD-1080p" in out.note and "/movies" in out.note and "25 GB" in out.note
    assert service.clients["movie"].added == []          # nothing before the yes
    done = await service.handle_turn("yes", "jack", now=NOON + 30)
    assert done is not None and done.ok and "added to Radarr" in done.note
    payload = service.clients["movie"].added[0]
    assert payload["tmdbId"] == 693134 and payload["qualityProfileId"] == 4
    assert payload["rootFolderPath"] == "/movies"
    assert payload["addOptions"] == {"searchForMovie": True}
    watches = work.live_watches("jack")
    assert len(watches) == 1 and watches[0].arr_id == 42 and watches[0].room == "lounge"
    assert watches[0].deadline == NOON + 30 + 24 * 3600  # 24 h from the yes


async def test_confirm_no_and_other_turn_cancels(tmp_path):
    service, work, _ = make_service(tmp_path, movies=[movie("Heat", 1995)])
    await service.start(parse("download Heat"), "jack", now=NOON)
    no = await service.handle_turn("no", "jack", now=NOON + 5)
    assert no is not None and "cancelled" in no.note
    assert service.clients["movie"].added == []
    await service.start(parse("download Heat"), "jack", now=NOON + 60)
    other = await service.handle_turn("what's the weather?", "jack", now=NOON + 70)
    assert other is None                                  # turn proceeds as usual
    assert work.live_pending("jack", now=NOON + 71) is None
    late_yes = await service.handle_turn("yes", "jack", now=NOON + 80)
    assert late_yes is None or "expired" in late_yes.note
    assert service.clients["movie"].added == []


async def test_confirm_expires(tmp_path):
    service, _work, _ = make_service(tmp_path, movies=[movie("Heat", 1995)])
    await service.start(parse("download Heat"), "jack", now=NOON)
    out = await service.handle_turn("yes", "jack", now=NOON + 301)
    assert out is not None and "expired" in out.note
    assert service.clients["movie"].added == []


async def test_only_owner_and_only_same_person_confirms(tmp_path):
    service, work, _ = make_service(tmp_path, movies=[movie("Heat", 1995)])
    out = await service.start(parse("download Heat"), "amy", now=NOON)
    assert not out.ok and "Only Jack" in out.note
    await service.start(parse("download Heat"), "jack", now=NOON)
    assert await service.handle_turn("yes", "amy", now=NOON + 5) is None
    assert work.live_pending("jack", now=NOON + 6) is not None   # not cancelled by Amy
    assert service.clients["movie"].added == []


async def test_ambiguous_offers_choices_then_year_picks(tmp_path):
    service, _work, _ = make_service(
        tmp_path, movies=[movie("Heat", 1995, tmdbId=949), movie("Heat", 1986, tmdbId=1)])
    out = await service.start(parse("download Heat"), "jack", now=NOON)
    assert out.ok and "Which 'Heat'?" in out.note and "1995" in out.note and "1986" in out.note
    assert service.clients["movie"].added == []
    done = await service.handle_turn("the 1995 one", "jack", now=NOON + 20)
    assert done is not None and done.ok and "Heat (1995)" in done.note
    assert service.clients["movie"].added[0]["tmdbId"] == 949


async def test_year_in_request_disambiguates(tmp_path):
    service, _work, _ = make_service(
        tmp_path, movies=[movie("Heat", 1995), movie("Heat", 1986)])
    out = await service.start(parse("download Heat from 1986"), "jack", now=NOON)
    assert "Heat (1986)" in out.note and "Add it?" in out.note


async def test_size_cap_and_disk_refusals(tmp_path):
    big = movie("Huge Film", 2024, size=40 * GB)
    service, work, _ = make_service(tmp_path, movies=[big])
    out = await service.start(parse("download Huge Film"), "jack", now=NOON)
    assert not out.ok and "over the 25 GB cap" in out.note
    assert work.live_pending("jack", now=NOON) is None
    service2, _, _ = make_service(tmp_path / "b", movies=[movie("Heat", 1995)])
    service2.clients["movie"].free = 1 * GB
    out = await service2.start(parse("download Heat"), "jack", now=NOON)
    assert not out.ok and "free" in out.note


async def test_not_found_and_series_latest_season(tmp_path):
    service, work, _ = make_service(tmp_path, shows=[series("Severance", 2022)])
    out = await service.start(parse("download Nonexistent Title XYZ"), "jack", now=NOON)
    assert not out.ok and "nothing was downloaded" in out.note
    out = await service.start(parse("download Severance"), "jack", now=NOON)
    assert "Severance (2022), latest season (2) only" in out.note
    done = await service.handle_turn("yes", "jack", now=NOON + 10)
    assert done is not None and done.ok
    payload = service.clients["series"].added[0]
    assert payload["addOptions"]["monitor"] == "latestSeason"
    assert work.live_watches("jack")[0].season == 2


async def test_series_explicit_season_payload(tmp_path):
    service, work, _ = make_service(tmp_path, shows=[series("Severance", 2022)])
    await service.start(parse("download Severance season 1"), "jack", now=NOON)
    await service.handle_turn("yes", "jack", now=NOON + 10)
    payload = service.clients["series"].added[0]
    assert payload["seasons"] == [{"seasonNumber": 1, "monitored": True},
                                  {"seasonNumber": 2, "monitored": False}]
    assert work.live_watches("jack")[0].season == 1


async def test_tool_offered_to_owner_only(tmp_path):
    service, work, _ = make_service(tmp_path, movies=[movie("Heat", 1995)])
    brain = SimpleNamespace(requests=service, home=None, speaker=None, bus=object(),
                            settings=service.settings, media=None)
    for speaker, offered in (("jack", True), ("amy", False)):
        ctx = ToolContext(brain=brain, session=SimpleNamespace(participants=(speaker,)),
                          speaker=speaker, kind="chat", now=NOON, timezone="Australia/Melbourne",
                          work=work)
        assert ("request_media" in [t.name for t in registry(ctx)]) is offered


# ── the watch state machine ──────────────────────────────────────────────

async def _watching(tmp_path, **kw):
    bus = FakeBus()
    jellyfin = kw.pop("jellyfin", FakeJellyfin(Found("1", "Dune: Part Two", "Movie", "mkv")))
    # Jellyfin must not find it at request time, only once downloaded.
    jellyfin.found = None
    service, work, store = make_service(
        tmp_path, movies=[movie("Dune: Part Two", 2024)], jellyfin=jellyfin, bus=bus, **kw)
    await service.start(parse("download Dune Part Two"), "jack", now=NOON)
    await service.handle_turn("yes", "jack", now=NOON + 10)
    return service, work, store, bus, jellyfin


async def test_watch_downloading_then_ready_exactly_once(tmp_path):
    service, work, store, bus, jellyfin = await _watching(tmp_path)
    arr = service.clients["movie"]
    arr.item_row = {"hasFile": False}
    arr.queue_rows = [{"movieId": 42, "size": 10 * GB, "sizeleft": 5 * GB, "status": "downloading"}]
    assert await service.poll_once(now=NOON + 60) == []
    assert work.live_watches("jack")[0].state == "downloading"
    assert work.live_watches("jack")[0].progress == 0.5
    arr.item_row = {"hasFile": True, "sizeOnDisk": 10 * GB}
    arr.queue_rows = []
    jellyfin.found = Found("1", "Dune: Part Two", "Movie", "mkv")
    sent = await service.poll_once(now=NOON + 3600)
    assert len(sent) == 1 and "is ready in Jellyfin" in sent[0] and "play it" in sent[0]
    assert jellyfin.refreshes == 1
    notices = bus.notices()
    assert len(notices) == 1 and notices[0]["kind"] == "download_ready"
    assert notices[0]["owner"] == "jack" and notices[0]["room"] == "lounge"
    # Exactly once: later polls send nothing, even after a restart (reopen the store).
    assert await service.poll_once(now=NOON + 7200) == []
    store.close()
    store2 = MemoryStore(tmp_path / "sc.db", BagEncoder())
    service.attach(work=WorkStore(store2))
    assert await service.poll_once(now=NOON + 7300) == []
    assert len(bus.notices()) == 1


async def test_watch_restart_resumes(tmp_path):
    service, _work, store, _bus, jellyfin = await _watching(tmp_path)
    store.close()                       # sc-core restart mid-download
    store2 = MemoryStore(tmp_path / "sc.db", BagEncoder())
    work2 = WorkStore(store2)
    assert len(work2.live_watches("jack")) == 1
    service.attach(work=work2)
    service.clients["movie"].item_row = {"hasFile": True}
    jellyfin.found = Found("1", "Dune: Part Two", "Movie", "mkv")
    sent = await service.poll_once(now=NOON + 3600)
    assert len(sent) == 1 and "ready" in sent[0]


async def test_watch_ready_but_jellyfin_cannot_see_it(tmp_path):
    service, work, _store, bus, _jellyfin = await _watching(tmp_path)
    service.clients["movie"].item_row = {"hasFile": True}
    # Jellyfin never finds it: verifying, silent, then one honest notice.
    assert await service.poll_once(now=NOON + 3600) == []
    assert work.live_watches("jack")[0].state == "verifying"
    sent = await service.poll_once(now=NOON + 3600 + rq.VERIFY_TIMEOUT_S + 120)
    assert len(sent) == 1 and "Jellyfin" in sent[0] and "can't see it" in sent[0]
    assert bus.notices()[0]["state"] == "ready_unverified"


async def test_watch_jellyfin_refresh_off(tmp_path):
    service, _work, _store, _bus, jellyfin = await _watching(tmp_path, requests_jellyfin_refresh=False)
    service.clients["movie"].item_row = {"hasFile": True}
    sent = await service.poll_once(now=NOON + 3600)
    assert len(sent) == 1 and "has downloaded and is ready" in sent[0]
    assert jellyfin.refreshes == 0


async def test_watch_too_big_failed_stalled_deadline(tmp_path):
    # Too big once grabbed: reported, never deleted.
    service, _work, _store, _bus, _jellyfin = await _watching(tmp_path / "big")
    arr = service.clients["movie"]
    arr.item_row = {"hasFile": False}
    arr.queue_rows = [{"movieId": 42, "size": 40 * GB, "sizeleft": 39 * GB, "status": "downloading"}]
    sent = await service.poll_once(now=NOON + 60)
    assert len(sent) == 1 and "over the 25 GB cap" in sent[0] and "haven't deleted" in sent[0]

    # Queue failure: a few polls of grace, then one plain failure notice.
    service, _work, _store, _bus, _jellyfin = await _watching(tmp_path / "fail")
    arr = service.clients["movie"]
    arr.item_row = {"hasFile": False}
    arr.queue_rows = [{"movieId": 42, "size": 5 * GB, "sizeleft": 5 * GB, "status": "failed",
                       "trackedDownloadStatus": "error", "trackedDownloadState": "downloadFailed",
                       "statusMessages": [{"title": "x", "messages": ["no seeds"]}]}]
    for i in range(3):
        assert await service.poll_once(now=NOON + 60 * (i + 1)) == []
    sent = await service.poll_once(now=NOON + 300)
    assert len(sent) == 1 and "failed to download" in sent[0] and "no seeds" in sent[0]
    assert await service.poll_once(now=NOON + 400) == []

    # Deadline with no release found.
    service, _work, _store, _bus, _jellyfin = await _watching(tmp_path / "slow")
    service.clients["movie"].item_row = {"hasFile": False}
    sent = await service.poll_once(now=NOON + 25 * 3600)
    assert len(sent) == 1 and "isn't ready after 24 hours" in sent[0]
    assert "no release found" in sent[0]


async def test_watch_series_first_episode_ready(tmp_path):
    bus = FakeBus()
    jellyfin = FakeJellyfin()
    service, _work, _store = make_service(tmp_path, shows=[series("Severance", 2022)],
                                        jellyfin=jellyfin, bus=bus)
    await service.start(parse("download Severance"), "jack", now=NOON)
    await service.handle_turn("yes", "jack", now=NOON + 10)
    arr = service.clients["series"]
    arr.item_row = {"statistics": {"episodeFileCount": 0}}
    arr.episode_rows = [{"seasonNumber": 2, "episodeFileId": 0}]
    assert await service.poll_once(now=NOON + 600) == []
    arr.episode_rows = [{"seasonNumber": 2, "episodeFileId": 99}]
    jellyfin.found = Found("9", "Severance S02E01", "Episode", "mkv")
    sent = await service.poll_once(now=NOON + 1200)
    assert len(sent) == 1 and "First episode of Severance (2022) season 2 is ready" in sent[0]


async def test_ready_announcement_speak_guardrails(tmp_path):
    settings = replace(Settings(), db_path=tmp_path / "sc.db")
    speaker = Speaker(settings)
    service, _work, _store, bus, jellyfin = await _watching(tmp_path, speaker=speaker)
    catalog = SimpleNamespace(
        anyone_home=True,
        of=lambda kind: [SimpleNamespace(id="script.keep_cortana_speak")] if kind == "script" else [])
    service.attach(home=SimpleNamespace(catalog=catalog))
    service.clients["movie"].item_row = {"hasFile": True}
    jellyfin.found = Found("1", "Dune: Part Two", "Movie", "mkv")
    sent = await service.poll_once(now=NOON + 3600)       # noon: proactive speech allowed
    assert len(sent) == 1
    notice = bus.notices()[0]
    assert notice["speak"] is True and notice["target"] == "media_player.lounge_party_time"


async def test_status(tmp_path):
    service, _work, _store, _bus, _jellyfin = await _watching(tmp_path)
    out = service.status("jack", now=NOON + 60)
    assert out.ok and "Dune: Part Two (2024)" in out.note
    assert not service.status("amy", now=NOON + 60).ok


# ── the real HTTP client against a fake Arr ──────────────────────────────

async def test_arr_client_http(tmp_path):
    seen = {}

    async def lookup(request):
        seen["key"] = request.headers.get("X-Api-Key")
        seen["term"] = request.query.get("term")
        return web.json_response([{"title": "Heat", "year": 1995, "tmdbId": 949, "id": 0}])

    async def add(request):
        seen["body"] = await request.json()
        return web.json_response({"id": 3, **seen["body"]}, status=201)

    async def queue(request):
        return web.json_response({"records": [{"movieId": 3, "size": 10, "sizeleft": 5}]})

    app = web.Application()
    app.router.add_get("/api/v3/movie/lookup", lookup)
    app.router.add_post("/api/v3/movie", add)
    app.router.add_get("/api/v3/queue", queue)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", port)
    await site.start()
    key_file = tmp_path / "radarr.key"
    key_file.write_text("test-key-not-a-secret\n", encoding="utf-8")
    try:
        client = ArrClient("movie", f"http://127.0.0.1:{port}", str(key_file))
        candidates = await client.lookup("Heat")
        assert candidates[0].label() == "Heat (1995)"
        assert seen["key"] == "test-key-not-a-secret" and seen["term"] == "Heat"
        added = await client.add({"title": "Heat", "tmdbId": 949})
        assert added["id"] == 3
        assert (await client.queue())[0]["movieId"] == 3
        missing = ArrClient("movie", f"http://127.0.0.1:{port}", str(tmp_path / "nope.key"))
        with pytest.raises(rq.NotConfigured) as exc:
            await missing.lookup("Heat")
        assert "0600" in str(exc.value) and "test-key" not in str(exc.value)
    finally:
        await runner.cleanup()
