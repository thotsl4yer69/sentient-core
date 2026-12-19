"""Cortana's media tools: Spotify, TV apps, Jellyfin and the Samsung (DLNA).
Download requests live in sc/requests.py; the router here can hand one over.

A request becomes a :class:`ToolCall`: by rules first (fast, and never a wrong device), then,
for requests that clearly want media but match no rule, by the model choosing a tool from a
fixed JSON schema (``route_prompt`` / ``from_route``). Tools run where they can:

* ``spotify`` / ``alexa`` / ``tv_app`` / ``play_url`` go to Home Assistant as a
  ``script.keep_cortana_media`` command over the same MQTT path as house control, so KEEP's
  rule of what Cortana may touch still applies. Spotify plays through Alexa's own Spotify
  link on an Echo (no Spotify login in Home Assistant).
* ``jellyfin`` is searched here (Jellyfin on ATHENA, with the key in ``jellyfin_key_path``);
  the stream then goes to the LG TV or Kodi with ``play_url``, or straight to the Samsung by
  DLNA (it has no Home Assistant integration: UPnP AVTransport from the Orin).
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import socket
import time
import urllib.parse
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

import aiohttp

log = logging.getLogger("sc.media")

SCRIPT = "script.keep_cortana_media"

# Echo speakers by the words people use for them (Alexa does the Spotify playing).
SPEAKERS = [
    (r"\bbath ?room\b", "media_player.bathroom"),
    (r"\bbed ?room\b|\bdownstairs\b", "media_player.downstairs"),
    (r"\bupstairs\b", "media_player.upstairs"),
    (r"\becho pop\b|\bmy room\b", "media_player.jack_s_2nd_echo_pop"),
    (r"\bhome theat(?:er|re)\b", "media_player.home_theater"),
    (r"\blounge\b|\bliving room\b|\beverywhere\b|\bparty\b", "media_player.lounge_party_time"),
]
SCREENS = [
    (r"\bsamsung\b", "samsung"),
    (r"\bplay ?room\b", "media_player.play_room_tv"),
    (r"\bkodi\b", "media_player.android"),
    (r"\blg\b|\blounge tv\b|\b(?:the )?tv\b|\btelly\b", "media_player.mami_minutes_tv"),
]
APPS = ["netflix", "youtube", "disney plus", "disney", "prime video", "amazon prime", "stan", "binge", "kayo",
        "abc iview", "iview", "sbs on demand", "plex", "jellyfin", "spotify", "apple tv", "paramount plus",
        "foxtel", "9now", "7plus", "10 play", "twitch"]

_POLITE = re.compile(r"^(?:(?:hey|ok|okay|yo)\s+)?(?:cortana\s+)?(?:(?:can|could|would|will) you\s+|please\s+)*")
_WANTS_MEDIA = re.compile(r"\b(?:play|put on|listen to|watch|open|launch|start|stream|cast|queue|download|grab)\b")


@dataclass
class ToolCall:
    tool: str                    # spotify, alexa, tv_app, play_url, jellyfin
    query: str = ""
    target: str = ""             # media_player entity, or "samsung"
    what: str = ""               # how Cortana describes it
    data: dict = field(default_factory=dict)

    def command_data(self) -> dict:
        return {"tool": self.tool, "query": self.query, "target": self.target if self.target != "samsung" else "",
                **self.data}


def _clean(text: str) -> str:
    t = text.strip().lower().replace("’", "'")
    t = _POLITE.sub("", t)
    t = re.sub(r"[^a-z0-9' ]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def _pick(t: str, table: list[tuple[str, str]]) -> tuple[str, str]:
    """(entity, the words that named it) for the first place named in the text."""
    for pat, ent in table:
        m = re.search(pat, t)
        if m:
            return ent, m.group(0)
    return "", ""


def _strip_place(q: str, words: str) -> str:
    if words:
        q = re.sub(rf"\s*\b(?:on|in|to|through)\s+(?:the\s+)?{re.escape(words.replace('the ', ''))}\b.*$", "", q)
        q = re.sub(rf"\s*\b{re.escape(words)}\b", "", q)
    return q.strip()


def parse(text: str) -> ToolCall | None:
    """A media tool call the words clearly ask for, or None (house rules and the model go next)."""
    t = _clean(text)
    if not t or re.match(r"^(?:is|are|what|whats|which|who|why|how|when|where|does|did)\b", t):
        return None

    # Spotify: "play Daft Punk on Spotify", "put on my discover weekly in the bathroom".
    if "spotify" in t and re.search(r"\b(?:play|put on|listen to|queue|start)\b", t):
        target, words = _pick(t, SPEAKERS)
        m = re.search(r"\b(?:play|put on|listen to|queue|start)\s+(?:some\s+)?(.+?)\s*(?:\b(?:on|from|in|through)\s+spotify\b|$)", t)
        q = _strip_place((m.group(1) if m else "").replace("spotify", "").strip(), words)
        q = q or "my music"
        return ToolCall("spotify", q, target, f"play {q} on Spotify")
    # Music without saying Spotify: "play some jazz in the bathroom", "play music".
    m = re.match(r"^(?:play|put on|listen to)\s+(?:some\s+)?(.*?\b(?:music|songs?|playlist|album|radio|tunes)\b.*)$", t)
    if m and not re.search(r"\b(?:tv|kodi|samsung|jellyfin|movie|film)\b", t):
        target, words = _pick(t, SPEAKERS)
        q = _strip_place(m.group(1), words)
        return ToolCall("spotify", q, target, f"play {q} on Spotify")

    # TV apps: "open Netflix", "launch YouTube on the TV".
    m = re.match(r"^(?:open|launch|start|go to|switch to|put on)\s+(?:the\s+)?(.+?)(?:\s+(?:app|on the tv|on tv|on the lg))*$", t)
    if m:
        name = m.group(1).strip()
        app = next((a for a in APPS if name == a or name.startswith(a + " ")), "")
        if app and app != "spotify":
            return ToolCall("tv_app", app, "", f"open {app} on the TV")

    # Jellyfin: anything that says Jellyfin, a show/episode, or the Samsung (which only takes streams).
    m = re.match(r"^(?:play|watch|put on|stream|cast|start)\s+(?:the\s+)?(?:show\s+|series\s+|movie\s+|film\s+)?(.+)$", t)
    if m and re.search(r"\bjellyfin\b|\bsamsung\b|\bepisode\b|\bseason\b|\bnext episode\b|\bshow\b|\bseries\b", t):
        target, words = _pick(t, SCREENS)
        q = m.group(1)
        q = re.sub(r"\s*\b(?:from|on|in)\s+jellyfin\b", "", q)
        q = re.sub(r"\bjellyfin\b", "", q)
        q = _strip_place(q, words)
        q = re.sub(r"\s*\b(?:the\s+)?(?:next\s+)?episode\s+of\s+", "", q)
        q = re.sub(r"^(?:the\s+)?(?:next\s+)?episode\s+(?:of\s+)?", "", q).strip()
        if q:
            return ToolCall("jellyfin", q, target or "media_player.mami_minutes_tv", f"play {q} from Jellyfin")
    return None


def wants_media(text: str) -> bool:
    """Worth asking the model to route: a media verb, and not a question."""
    t = _clean(text)
    return bool(_WANTS_MEDIA.search(t)) and not re.match(r"^(?:is|are|what|whats|which|who|why|how)\b", t)


ROUTE_SCHEMA = {
    "type": "object",
    "properties": {
        "tool": {"type": "string", "enum": ["spotify", "tv_app", "jellyfin", "movie", "request", "none"]},
        "query": {"type": "string"},
        "where": {"type": "string", "enum": ["", "lounge", "bedroom", "bathroom", "upstairs", "echo pop",
                                             "home theater", "tv", "kodi", "samsung", "play room"]},
    },
    "required": ["tool", "query", "where"],
}


def route_prompt(text: str) -> list[dict[str, str]]:
    return [
        {"role": "system", "content":
            "You route a household request to one media tool. Tools: spotify (music, songs, artists, "
            "playlists, podcasts on the house speakers), tv_app (open an app such as Netflix or YouTube on the "
            "LG TV; query is the app name), jellyfin (a TV show or film from the home Jellyfin library), movie "
            "(a film from the Orin movie archive; query is the title), request (download/get a film or show "
            "they don't have yet, through Radarr/Sonarr; query is the title, with the year or season if said), "
            "none (anything else). 'where' is the room "
            "or screen named, or empty. A named show or film is jellyfin unless an app is named; never guess an app "
            "the person didn't name. Answer with JSON only."},
        {"role": "user", "content": text},
    ]


def from_route(raw: str) -> ToolCall | None:
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    tool = str(data.get("tool") or "none")
    q = " ".join(str(data.get("query") or "").split())[:120]
    where = str(data.get("where") or "")
    if tool == "none" or not q:
        return None
    if tool == "spotify":
        target, _ = _pick(where, SPEAKERS)
        return ToolCall("spotify", q, target, f"play {q} on Spotify")
    if tool == "tv_app":
        return ToolCall("tv_app", q.lower(), "", f"open {q} on the TV")
    if tool == "jellyfin":
        target, _ = _pick(where, SCREENS)
        return ToolCall("jellyfin", q, target or "media_player.mami_minutes_tv", f"play {q} from Jellyfin")
    if tool == "movie":
        return ToolCall("movie", q, "kodi" if "kodi" in where else ("tv" if where else ""), f"play {q}")
    if tool == "request":
        return ToolCall("request", q, where, f"download {q}")
    return None


# ── Jellyfin ────────────────────────────────────────────────────────────────

@dataclass
class Found:
    id: str
    name: str
    kind: str
    container: str = ""


class Jellyfin:
    def __init__(self, url: str, key: str):
        self.url = url.rstrip("/")
        self.key = key
        self._user: str | None = None

    async def _get(self, http: aiohttp.ClientSession, path: str, **params) -> dict | list:
        async with http.get(self.url + path, params=params, headers={"X-Emby-Token": self.key},
                            timeout=aiohttp.ClientTimeout(total=6)) as r:
            if r.status != 200:
                raise RuntimeError(f"Jellyfin HTTP {r.status} for {path}")
            return await r.json(content_type=None)

    async def user(self, http: aiohttp.ClientSession) -> str:
        if self._user is None:
            users = await self._get(http, "/Users")
            admin = [u for u in users if (u.get("Policy") or {}).get("IsAdministrator")] or users
            self._user = admin[0]["Id"]
        return self._user

    async def find(self, http: aiohttp.ClientSession, query: str) -> Found | None:
        """The best match for a title: a film, or the next unwatched episode of a show."""
        uid = await self.user(http)
        q = re.sub(r"\b(?:season|series)\s+\d+\b", "", query).strip() or query
        data = await self._get(http, f"/Users/{uid}/Items", searchTerm=q, Recursive="true", Limit="8",
                               IncludeItemTypes="Movie,Series,Episode,MusicVideo,Video", Fields="Container")
        items = data.get("Items") or []
        if not items:
            return None
        nq = _clean(q)
        items.sort(key=lambda i: (_clean(i.get("Name", "")) != nq, i.get("Type") == "Episode"))
        best = items[0]
        if best.get("Type") == "Series":
            eps = await self._get(http, f"/Shows/{best['Id']}/Episodes", UserId=uid, Fields="Container,UserData")
            episodes = eps.get("Items") or []
            if not episodes:
                return None
            nxt = next((e for e in episodes if not (e.get("UserData") or {}).get("Played")), episodes[0])
            label = f"{best['Name']} S{nxt.get('ParentIndexNumber', 0):02d}E{nxt.get('IndexNumber', 0):02d}"
            return Found(nxt["Id"], label, "Episode", str(nxt.get("Container") or ""))
        return Found(best["Id"], best.get("Name", query), best.get("Type", ""), str(best.get("Container") or ""))

    async def refresh(self, http: aiohttp.ClientSession) -> None:
        """Ask Jellyfin to rescan its libraries (a download landing on the Orin may not
        be seen by Jellyfin on ATHENA until it rescans; sc/requests.py)."""
        async with http.post(self.url + "/Library/Refresh", headers={"X-Emby-Token": self.key},
                             timeout=aiohttp.ClientTimeout(total=10)) as r:
            if r.status not in (200, 204):
                raise RuntimeError(f"Jellyfin HTTP {r.status} for /Library/Refresh")

    def stream(self, item: Found) -> tuple[str, str]:
        """(url, mime) a TV can open: the file itself when it is MP4, otherwise an MP4 transcode."""
        base = f"{self.url}/Videos/{item.id}/stream.mp4"
        if item.container.split(",")[0] in ("mp4", "m4v", "mov"):
            params = {"static": "true", "api_key": self.key}
        else:
            params = {"VideoCodec": "h264", "AudioCodec": "aac", "AudioChannels": "2", "api_key": self.key}
        return base + "?" + urllib.parse.urlencode(params), "video/mp4"


# ── DLNA push (the Samsung) ─────────────────────────────────────────────────

AVT = "urn:schemas-upnp-org:service:AVTransport:1"


@dataclass
class Renderer:
    name: str
    maker: str
    control: str  # AVTransport control URL


def _discover_sync(timeout: float = 2.5) -> list[str]:
    msg = (b"M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nMAN: \"ssdp:discover\"\r\nMX: 2\r\n"
           b"ST: urn:schemas-upnp-org:device:MediaRenderer:1\r\n\r\n")
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    s.settimeout(0.5)
    found: list[str] = []
    try:
        s.sendto(msg, ("239.255.255.250", 1900))
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                data, _ = s.recvfrom(4096)
            except TimeoutError:
                continue
            for line in data.decode(errors="ignore").splitlines():
                if line.lower().startswith("location:"):
                    loc = line.split(":", 1)[1].strip()
                    if loc not in found:
                        found.append(loc)
    finally:
        s.close()
    return found


def _text(el: ET.Element | None, tag: str) -> str:
    if el is None:
        return ""
    for child in el.iter():
        if child.tag.endswith("}" + tag) or child.tag == tag:
            return (child.text or "").strip()
    return ""


async def find_renderer(http: aiohttp.ClientSession, match: str) -> Renderer | None:
    """The first DLNA renderer whose name or maker contains ``match`` (case ignored)."""
    for loc in await asyncio.to_thread(_discover_sync):
        try:
            async with http.get(loc, timeout=aiohttp.ClientTimeout(total=4)) as r:
                root = ET.fromstring(await r.read())
        except (aiohttp.ClientError, asyncio.TimeoutError, ET.ParseError):
            continue
        device = next((e for e in root.iter() if e.tag.endswith("device")), None)
        name, maker = _text(device, "friendlyName"), _text(device, "manufacturer")
        if match.lower() not in f"{name} {maker}".lower():
            continue
        for svc in root.iter():
            if not svc.tag.endswith("service"):
                continue
            if _text(svc, "serviceType").startswith("urn:schemas-upnp-org:service:AVTransport"):
                return Renderer(name, maker, urllib.parse.urljoin(loc, _text(svc, "controlURL")))
    return None


def _soap(action: str, args: str) -> bytes:
    return (f'<?xml version="1.0" encoding="utf-8"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
            f's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body><u:{action} xmlns:u="{AVT}">'
            f"<InstanceID>0</InstanceID>{args}</u:{action}></s:Body></s:Envelope>").encode()


def didl(url: str, title: str, mime: str) -> str:
    return ('<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" xmlns:dc="http://purl.org/dc/elements/1.1/" '
            'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/"><item id="0" parentID="-1" restricted="1">'
            f"<dc:title>{html.escape(title)}</dc:title><upnp:class>object.item.videoItem</upnp:class>"
            f'<res protocolInfo="http-get:*:{mime}:*">{html.escape(url)}</res></item></DIDL-Lite>')


async def dlna_play(http: aiohttp.ClientSession, r: Renderer, url: str, title: str, mime: str) -> None:
    async def call(action: str, args: str = "") -> None:
        headers = {"Content-Type": 'text/xml; charset="utf-8"', "SOAPACTION": f'"{AVT}#{action}"'}
        async with http.post(r.control, data=_soap(action, args), headers=headers,
                             timeout=aiohttp.ClientTimeout(total=6)) as resp:
            if resp.status != 200 and action != "Stop":
                raise RuntimeError(f"{r.name} refused {action} (HTTP {resp.status})")
    await call("Stop")
    meta = html.escape(didl(url, title, mime))
    await call("SetAVTransportURI", f"<CurrentURI>{html.escape(url)}</CurrentURI><CurrentURIMetaData>{meta}</CurrentURIMetaData>")
    await call("Play", "<Speed>1</Speed>")


class MediaTools:
    """Runs the tool calls that happen on the Orin (Jellyfin search, DLNA). The rest go to HA."""

    def __init__(self, jellyfin: Jellyfin | None, dlna_match: str = "samsung"):
        self.jellyfin = jellyfin
        self.dlna_match = dlna_match
        self._http: aiohttp.ClientSession | None = None

    async def http(self) -> aiohttp.ClientSession:
        if self._http is None or self._http.closed:
            self._http = aiohttp.ClientSession()
        return self._http

    async def resolve(self, call: ToolCall) -> ToolCall | str:
        """A jellyfin call becomes a play_url call (or the note of what went wrong); a Samsung
        target is played here and returns the note."""
        if call.tool != "jellyfin":
            return call
        if self.jellyfin is None:
            return "Jellyfin isn't set up on the Orin (jellyfin_url / jellyfin.key), so nothing was played."
        http = await self.http()
        try:
            item = await self.jellyfin.find(http, call.query)
        except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError, KeyError) as exc:
            log.warning("jellyfin search for %r failed: %s", call.query, exc)
            return "Jellyfin on ATHENA didn't answer, so nothing was played (is the PC on?)."
        if item is None:
            return f"Jellyfin has nothing called '{call.query}', so nothing was played."
        url, mime = self.jellyfin.stream(item)
        if call.target == "samsung":
            try:
                r = await find_renderer(http, self.dlna_match)
                if r is None:
                    return f"Found {item.name} in Jellyfin, but the Samsung TV didn't answer (is it on?)."
                await dlna_play(http, r, url, item.name, mime)
            except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError) as exc:
                log.warning("DLNA push to the Samsung failed: %s", exc)
                return f"Found {item.name} in Jellyfin, but the Samsung TV refused it: {exc}."
            return f"Done: sent {item.name} from Jellyfin to the Samsung TV ({r.name})."
        return ToolCall("play_url", item.name, call.target, f"play {item.name} from Jellyfin",
                        {"url": url, "mime": mime, "title": item.name})

    async def close(self) -> None:
        if self._http is not None and not self._http.closed:
            await self._http.close()
