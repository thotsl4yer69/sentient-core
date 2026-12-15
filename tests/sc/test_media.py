"""Media tool routing (sc/media.py): rules, the model router's JSON, DLNA SOAP."""

import json

import pytest

from sc import media


@pytest.mark.parametrize("text,tool,query,target", [
    ("play Daft Punk on Spotify", "spotify", "daft punk", ""),
    ("Cortana, play some jazz on spotify in the bathroom", "spotify", "jazz", "media_player.bathroom"),
    ("put on my discover weekly playlist in the lounge", "spotify", "my discover weekly playlist",
     "media_player.lounge_party_time"),
    ("play music", "spotify", "music", ""),
    ("open Netflix", "tv_app", "netflix", ""),
    ("launch youtube on the tv", "tv_app", "youtube", ""),
    ("play the next episode of Bluey", "jellyfin", "bluey", "media_player.mami_minutes_tv"),
    ("play Severance from Jellyfin", "jellyfin", "severance", "media_player.mami_minutes_tv"),
    ("play Heat on the Samsung", "jellyfin", "heat", "samsung"),
    ("watch the show Bluey on kodi", "jellyfin", "bluey", "media_player.android"),
])
def test_rules(text, tool, query, target):
    call = media.parse(text)
    assert call is not None, text
    assert (call.tool, call.query, call.target) == (tool, query, target)


@pytest.mark.parametrize("text", [
    "what's playing on spotify?",
    "is the tv on",
    "play Aliens",          # the movie archive (house rules) handles plain titles
    "pause the tv",
    "tell me a joke",
    "open the garage",
])
def test_not_media_rules(text):
    assert media.parse(text) is None


def test_wants_media():
    assert media.wants_media("put on something chill for dinner")
    assert not media.wants_media("what's the weather")
    assert not media.wants_media("is anything playing?")


def test_router_json():
    call = media.from_route(json.dumps({"tool": "spotify", "query": "chill dinner jazz", "where": "lounge"}))
    assert (call.tool, call.query, call.target) == ("spotify", "chill dinner jazz", "media_player.lounge_party_time")
    assert media.from_route(json.dumps({"tool": "none", "query": "x", "where": ""})) is None
    assert media.from_route("not json") is None
    movie = media.from_route(json.dumps({"tool": "movie", "query": "Heat", "where": "kodi"}))
    assert (movie.tool, movie.target) == ("movie", "kodi")


def test_command_data_hides_samsung():
    call = media.ToolCall("play_url", "Heat", "samsung", data={"url": "http://x/y.mp4"})
    assert call.command_data() == {"tool": "play_url", "query": "Heat", "target": "", "url": "http://x/y.mp4"}


def test_jellyfin_stream_urls():
    jf = media.Jellyfin("http://192.168.1.168:8096/", "k")
    url, mime = jf.stream(media.Found("abc", "Heat", "Movie", "mp4"))
    assert url.startswith("http://192.168.1.168:8096/Videos/abc/stream.mp4?static=true")
    assert mime == "video/mp4"
    url, _ = jf.stream(media.Found("def", "Show", "Episode", "mkv"))
    assert "VideoCodec=h264" in url and "static" not in url


def test_dlna_soap_escapes_metadata():
    meta = media.didl("http://h/a.mp4?x=1&y=2", "Tom & Jerry", "video/mp4")
    assert "Tom &amp; Jerry" in meta and "x=1&amp;y=2" in meta
    body = media._soap("Play", "<Speed>1</Speed>").decode()
    assert "<u:Play xmlns:u=\"urn:schemas-upnp-org:service:AVTransport:1\">" in body
