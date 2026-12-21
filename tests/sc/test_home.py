"""House control: the command rules against KEEP's real entities, and the MQTT round trip."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import replace

import httpx
import pytest

from sc.home import RESULT, Catalog, Command, HomeControl, Miss, parse

# KEEP as it is on 2026-12-14 (no lights in Home Assistant), plus a light for the light rules.
KEEP = {
    "ts": 0,
    "mode": "Home",
    "modes": ["Home", "Away", "Night"],
    "items": [
        {"id": "script.keep_goodnight", "name": "KEEP: Goodnight", "state": "off"},
        {"id": "script.keep_home", "name": "KEEP: I'm home", "state": "off"},
        {"id": "script.keep_leaving", "name": "KEEP: I'm leaving", "state": "off"},
        {"id": "script.keep_movie_mode", "name": "KEEP: Movie mode", "state": "off"},
        {"id": "script.keep_play_movie", "name": "KEEP: play a movie", "state": "off"},
        {"id": "media_player.android", "name": "Android Kodi", "area": "Lounge", "state": "off"},
        {"id": "media_player.downstairs", "name": "Bedroom", "area": "Bedroom", "state": "idle"},
        {"id": "media_player.lounge_party_time", "name": "Party Time", "area": "Lounge", "state": "idle"},
        {"id": "media_player.mami_minutes_tv", "name": "mami minutes tv TV", "area": "Lounge",
         "state": "playing", "title": "Bluey"},
        {"id": "media_player.sonos_move", "name": "Sonos Move", "area": "", "state": "unavailable"},
    ],
}


def cat(**over) -> Catalog:
    data = json.loads(json.dumps(KEEP))
    data["ts"] = time.time()
    data.update(over)
    return Catalog.parse(json.dumps(data))


def with_light() -> Catalog:
    data = json.loads(json.dumps(KEEP))
    data["items"].append({"id": "light.lounge_lamp", "name": "Lounge lamp", "area": "Lounge", "state": "off"})
    data["ts"] = time.time()
    return Catalog.parse(json.dumps(data))


@pytest.mark.parametrize("text, action, entity, data", [
    ("Movie mode", "script.turn_on", "script.keep_movie_mode", {}),
    ("Hey Cortana, movie mode please", "script.turn_on", "script.keep_movie_mode", {}),
    ("Can you put on movie mode?", "script.turn_on", "script.keep_movie_mode", {}),
    ("Goodnight Cortana", "script.turn_on", "script.keep_goodnight", {}),
    ("I'm home!", "script.turn_on", "script.keep_home", {}),
    ("set the house to away", "input_select.select_option", "input_select.house_mode", {"option": "Away"}),
    ("night mode", "input_select.select_option", "input_select.house_mode", {"option": "Night"}),
    ("pause the TV", "media_player.media_pause", "media_player.mami_minutes_tv", {}),
    ("pause", "media_player.media_pause", "media_player.mami_minutes_tv", {}),  # the only one playing
    ("mute the lounge tv", "media_player.volume_mute", "media_player.mami_minutes_tv", {"is_volume_muted": True}),
    ("unmute the telly", "media_player.volume_mute", "media_player.mami_minutes_tv", {"is_volume_muted": False}),
    ("turn off Kodi", "media_player.turn_off", "media_player.android", {}),
    ("set the volume on party time to 30", "media_player.volume_set", "media_player.lounge_party_time",
     {"volume_level": 0.3}),
    ("play the TV", "media_player.media_play", "media_player.mami_minutes_tv", {}),
    ("play Aliens on kodi", "script.turn_on", "script.keep_play_movie", None),
    ("I want to watch the matrix", "script.turn_on", "script.keep_play_movie", None),
    ("suggest a movie", "script.turn_on", "script.keep_play_movie", None),
    ("what movie should we watch?", "script.turn_on", "script.keep_play_movie", None),
])
def test_commands(text, action, entity, data):
    found = parse(text, cat())
    assert isinstance(found, Command), found
    if entity == "script.keep_play_movie":
        assert found.entity == entity and found.action == "script.keep_play_movie"
        assert found.data["action"] in ("play", "suggest")
        return
    assert (found.action, found.entity, found.data) == (action, entity, data)


def test_movie_titles_and_place():
    found = parse("play Aliens on kodi", cat())
    assert found.data == {"title": "aliens", "action": "play", "where": "kodi"}
    assert parse("suggest a film", cat()).data == {"action": "suggest"}


@pytest.mark.parametrize("text", [
    "Is the TV on?", "What's playing in the lounge?", "Tell me about movie modes in old cinemas and why they mattered",
    "I'm leaving work in an hour, what should I cook tonight?", "hello", "what time is it",
    "Who won the cricket?", "play some music",
])
def test_not_commands(text):
    assert not isinstance(parse(text, cat()), Command)


def test_unmatched_control_is_said_not_done():
    found = parse("turn on the kitchen lights", cat())
    assert isinstance(found, Miss) and "no lights" in found.note
    found = parse("turn off the speaker", cat())  # several speakers: ambiguous
    assert isinstance(found, Miss) and "nothing was changed" in found.note


def test_lights():
    c = with_light()
    assert (parse("turn on the lounge lamp", c).action, parse("turn on the lounge lamp", c).entity) == \
        ("light.turn_on", "light.lounge_lamp")
    assert parse("lounge lights off", c).action == "light.turn_off"
    dim = parse("dim the lounge light", c)
    assert dim.action == "light.turn_on" and dim.data == {"brightness_pct": 30}
    assert parse("lounge lights to 60 percent", c).data == {"brightness_pct": 60}


def test_no_catalog_means_no_commands():
    assert parse("movie mode", None) is None


def test_catalog_text_for_the_prompt():
    class Bus:
        def subscribe(self, *a):
            pass

    home = HomeControl(Bus())
    home._on_catalog("sc/home/catalog", json.dumps({**KEEP, "ts": time.time()}).encode())
    text = home.describe()
    assert "Movie mode" in text and "House Mode: Home." in text and "Bluey" in text
    assert "No lights are connected" in text
    home._on_catalog("sc/home/catalog", json.dumps({**KEEP, "ts": time.time() - 3600}).encode())
    assert home.describe() is None  # stale: not trusted


class FakeBus:
    """Answers each command like KEEP's automation would, on the paho thread's behalf."""

    def __init__(self, answer=True, delay=0.0):
        self.handlers = {}
        self.sent = []
        self.answer, self.delay = answer, delay

    def subscribe(self, topic, handler):
        self.handlers[topic] = handler

    def publish(self, topic, payload, retain=False, qos=1):
        self.sent.append((topic, payload))
        if topic == "sc/home/cmd" and self.answer is not None:
            data = json.loads(payload)
            reply = json.dumps({"id": data["id"], "ok": self.answer, "say": "Movie mode is on."}).encode()
            loop = asyncio.get_event_loop()
            loop.call_later(self.delay, lambda: self.handlers[RESULT](RESULT, reply))
        return True


async def test_round_trip_ok_failed_and_silent():
    home = HomeControl(FakeBus())
    note = await home.run(Command("script.turn_on", "script.keep_movie_mode", "Movie mode"), "jack", 2)
    assert note.startswith("Done: Movie mode.") and "Movie mode is on." in note
    home = HomeControl(FakeBus(answer=False))
    assert "did NOT work" in await home.run(Command("script.turn_on", "script.x", "X"), "jack", 2)
    home = HomeControl(FakeBus(answer=None))
    assert "hasn't confirmed" in await home.run(Command("script.turn_on", "script.x", "X"), "jack", 0.2)


async def test_turn_runs_the_command_and_tells_the_model(tmp_path, encoder, tokens, fake_llm):
    from sc.api import create_app
    from sc.brain import Brain
    from sc.config import Settings
    from sc.llm import LLMClient
    from sc.memory import MemoryStore

    raw, store_tokens = tokens
    settings = replace(Settings(), db_path=tmp_path / "sc.db", home_control=True)
    store = MemoryStore(settings.db_path, encoder)
    bus = FakeBus()
    home = HomeControl(bus)
    home._on_catalog("sc/home/catalog", json.dumps({**KEEP, "ts": time.time()}).encode())
    brain = Brain(settings, store, LLMClient(fake_llm.url, "fake"), home=home)
    app = create_app(settings, brain, store_tokens)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://sc") as c:
        r = await c.post("/v1/chat/completions", json={"messages": [{"role": "user", "content": "movie mode"}]},
                         headers={"Authorization": f"Bearer {raw['jack']}"})
        assert r.status_code == 200
    cmd = json.loads(next(p for t, p in bus.sent if t == "sc/home/cmd"))
    assert cmd["entity_id"] == "script.keep_movie_mode" and cmd["speaker"] == "jack"
    sent = fake_llm.requests[-1]["messages"]
    assert sent[-1]["content"] == "movie mode"
    assert "## Just now in the house\nDone: Movie mode." in sent[0]["content"]
    assert "control the house through KEEP" in sent[0]["content"]
    assert store.stats()["memories"] == 0  # a command is not remembered as a fact
    # The log keeps the person's words, not the note.
    assert next(m.content for m in store.history(store.open_session(["jack"], idle_s=1800), 4)) == "movie mode"
    store.close()


# The floor plan Jack sent on 21 Dec 2026, as KEEP publishes it.
ROOMS = [
    {"name": "Lounge", "floor": "Ground Floor", "aliases": ["Living room"]},
    {"name": "Kitchen", "floor": "Ground Floor", "aliases": []},
    {"name": "Main Bedroom", "floor": "First Floor", "aliases": ["Bedroom", "Master bedroom"]},
    {"name": "Green Room", "floor": "First Floor", "aliases": ["Family room"]},
    {"name": "Workshop", "floor": "First Floor", "aliases": ["Work room", "Extra bedroom"]},
]


def with_rooms() -> Catalog:
    data = json.loads(json.dumps(KEEP))
    data["ts"] = time.time()
    data["rooms"] = ROOMS
    data["items"].append({"id": "media_player.green_echo", "name": "Echo Dot", "area": "Green Room",
                          "state": "idle"})
    data["items"].append({"id": "light.workshop", "name": "Bench", "area": "Workshop", "state": "off"})
    return Catalog.parse(json.dumps(data))


def test_rooms_are_parsed_by_floor():
    c = with_rooms()
    assert c.floors() == [("Ground Floor", ["Lounge", "Kitchen"]),
                          ("First Floor", ["Main Bedroom", "Green Room", "Workshop"])]
    assert c.room("family room").name == "Green Room"
    assert c.room("living room").name == "Lounge"
    assert c.room("attic") is None


def test_room_aliases_find_devices():
    c = with_rooms()
    assert parse("pause the family room speaker", c).entity == "media_player.green_echo"
    assert parse("turn on the work room light", c).entity == "light.workshop"
    assert parse("pause the green room speaker", c).entity == "media_player.green_echo"


def test_no_rooms_published_changes_nothing():
    c = cat()
    assert c.rooms == [] and c.floors() == []
    bad = Catalog.parse(json.dumps({**KEEP, "rooms": "nope"}))
    assert bad.rooms == []
    odd = Catalog.parse(json.dumps({**KEEP, "rooms": [{"name": ""}, 7, "Foyer",
                                                      {"name": "Dining", "aliases": "x"}]}))
    assert [(r.name, r.aliases) for r in odd.rooms] == [("Foyer", []), ("Dining", [])]


def test_rooms_line_in_the_prompt():
    class Bus:
        def subscribe(self, *a):
            pass

    home = HomeControl(Bus())
    home._on_catalog("sc/home/catalog", json.dumps({**KEEP, "ts": time.time(), "rooms": ROOMS}).encode())
    assert "Rooms: Ground Floor: Lounge, Kitchen; First Floor: Main Bedroom, Green Room, Workshop." \
        in home.describe()
    home._on_catalog("sc/home/catalog", json.dumps({**KEEP, "ts": time.time()}).encode())
    assert "Rooms:" not in home.describe()
