"""sc-avatar: the ATHENA screen (standard library only: http.server and http.client).

ATHENA is the Orin's one screen: Cortana's 3D avatar with lip sync, chat, the model picker and the
Orin's apps. The page is sc/avatar/web/ (three.js and the CC0 Athena model are vendored there).

    /                 -> the ATHENA page (index.html)
    /<file>           -> sc/avatar/web/<file>; text files gzipped when the browser accepts it, every
                         file with an ETag so a revisit costs a 304 (the Orin's WiFi sends slowly)
    /airi/...         -> 301 to / (the old AIRI page's address, kept for bookmarks)
    /api/chat         POST -> sc-core /v1/chat/completions (streamed), the configured person's token added
    /api/speech       POST -> sc-core /v1/audio/speech (WAV from sc-core's Piper voice: the page's lip
                         sync is computed from this audio)
    /api/transcribe   POST -> ffmpeg -> sc-stt (browser microphone; browsers allow it on HTTPS only)
    /api/models       GET / POST {"id"} -> sc-model-picker on loopback (one model loaded at a time;
                         the same picker that serves Home Assistant's select.orin_model)
    /api/apps         GET -> up/down of the Orin's apps (sc.apps probes, cached)
    /api/avatars      GET -> the avatars: web/models (.vrm / .glb, and .orb: a fairy-orb preset, a few
                         bytes of JSON drawn by orb.mjs in 2D) and the ones added from the screen
                         (SC_AVATAR_STATE/avatars, served as /user-avatars/...), named from their VRM
                         metadata, with the one chosen on any screen as "default"
    /api/avatar       POST {"url"} -> remember the chosen avatar for every screen (SC_AVATAR_STATE)
    /api/avatar-thumb GET ?url= -> the picture stored in a VRM's metadata (its thumbnail)
    /api/avatars/upload  POST ?name=<file>.vrm, the file as the body -> added to SC_AVATAR_STATE/avatars
                         (streamed to disk; refused unless its VRM licence lets anyone use it as an avatar)
    /api/avatars/remove  POST {"url"} -> delete an avatar added from the screen (never a shipped one)
    /api/moves        GET -> the moves in web/moves (.vrma) and the words that ask for each
                         (moves/moves.json, optional). A file dropped into either folder is
                         offered on the next request: no restart, no rebuild.
    /api/status       GET -> sc-core up?, RAM, temperature, KEEP's address
    /ca.crt           -> the local CA certificate (deploy/v3/make-cert.sh), to install on a phone or PC
    /healthz          -> {"status": "ok"}

Environment (sc-avatar.service sets these):
    SC_AVATAR_DIR     the page (default: sc/avatar/web beside this file); must contain index.html
    SC_AVATAR_HOST    bind address (default 0.0.0.0: any browser on the LAN)
    SC_AVATAR_PORT    default 8780
    SC_AVATAR_CORE    sc-core's host:port (default 127.0.0.1:8770)
    SC_AVATAR_TOKENS  sc-core's token file (default /etc/sc/tokens)
    SC_AVATAR_USER    whose token the screen talks with (default jack): memory is that person's
    SC_AVATAR_STT     sc-stt's (whisper-server) host:port (default 127.0.0.1:18081)
    SC_AVATAR_PICKER  sc-model-picker's loopback HTTP host:port (default 127.0.0.1:8773)
    SC_AVATAR_KEEP    KEEP's address for the link back (default http://192.168.1.143/keep-home/orin)
    SC_AVATAR_TLS_PORT  also serve HTTPS on this port (e.g. 8781), with SC_AVATAR_TLS_CERT and
                      SC_AVATAR_TLS_KEY (default /etc/sc/tls/server.{crt,key}). Browsers only allow the
                      microphone on HTTPS. Plain HTTP on SC_AVATAR_PORT keeps working.
    SC_AVATAR_CA      the CA certificate offered at /ca.crt (default /etc/sc/tls/ca.crt)
    SC_AVATAR_URL     the one address ATHENA should be opened at (e.g. https://nano-desktop.<tailnet>.ts.net:8781/,
                      with a Tailscale certificate): a page load at any other address is sent there. The API
                      and files still answer everywhere. Empty (the default): no redirect. ?here keeps a
                      browser on the address it used (for a device without Tailscale).
    SC_AVATAR_STATE   where added avatars and the chosen avatar are kept (default $STATE_DIRECTORY, which
                      sc-avatar.service's StateDirectory= sets to /var/lib/sc-avatar); unwritable = the
                      screen can still switch avatars, but not add or remove them or remember the choice

Memory: files over STREAM_OVER (the avatars) are streamed from disk and never held in RAM, so adding
avatars costs disk, not memory (sc-avatar runs with MemoryMax=250M). The 3D model itself is drawn by
the browser that shows ATHENA, so only one avatar is ever loaded, on that screen.
"""

from __future__ import annotations

import gzip
import hashlib
import http.client
import json
import logging
import os
import re
import shutil
import ssl
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from email.parser import BytesParser
from email.policy import default as email_policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

log = logging.getLogger("sc.avatar")

WEB = Path(__file__).with_name("web")
MAX_BODY = 1 << 20
MAX_AUDIO = 10 << 20  # one spoken turn: a few hundred KB of webm/opus, at most ~1 MB of WAV
CONFIG_ERROR = 78  # systemd: RestartPreventExitStatus=78
APPS_TTL_S = 15
TYPES = {
    ".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
    ".json": "application/json", ".svg": "image/svg+xml", ".png": "image/png", ".jpg": "image/jpeg",
    ".webp": "image/webp", ".ico": "image/x-icon", ".glb": "model/gltf-binary", ".wasm": "application/wasm",
    ".vrm": "model/gltf-binary", ".vrma": "model/gltf-binary", ".orb": "application/json",
    ".woff2": "font/woff2", ".txt": "text/plain; charset=utf-8", ".md": "text/plain; charset=utf-8",
}
COMPRESS = {".html", ".js", ".mjs", ".css", ".json", ".svg", ".txt", ".md", ".glb", ".vrm", ".vrma"}
# Big files that change only with a release: the browser may reuse them for a day without asking.
# moves/ is not one: a reworked move must show on the next page load (the ETag makes the check a 304).
LONG_CACHE = ("vendor/", "models/", "user-avatars/")
STREAM_OVER = 2 << 20  # bigger files are sent from disk in chunks, not cached in RAM
MAX_AVATAR = 120 << 20  # one added avatar
MAX_ADDED = 12  # avatars added from the screen
MIN_FREE = 512 << 20  # disk left free after an upload
THUMB_MAX = 600 << 10  # bigger thumbnails aren't offered to the picker (the Orin's WiFi is slow)
USER = "user-avatars/"
ORB = ".orb"  # a fairy-orb preset (shipped in web/models only; never added from the screen)
ORB_MAX = 4 << 10
# Control tokens some chat front ends put in turns; sc-core never needs them.
CONTROL = re.compile(r"<\|[A-Z_]+(?:[ :][^|>]*)?\|?>")


@dataclass(frozen=True)
class Config:
    web: Path
    token: str  # never logged
    host: str = "0.0.0.0"
    port: int = 8780
    core_host: str = "127.0.0.1"
    core_port: int = 8770
    user: str = "jack"
    stt_host: str = "127.0.0.1"
    stt_port: int = 18081
    picker_host: str = "127.0.0.1"
    picker_port: int = 8773
    keep_url: str = "http://192.168.1.143/keep-home/orin"
    ca_cert: Path | None = None
    canonical: str = ""  # SC_AVATAR_URL: page loads elsewhere are redirected here
    state: Path | None = None  # added avatars (state/avatars) and the chosen one (state/choice.json)


def clean_chat(raw: bytes) -> bytes:
    """The page's chat request as sc-core should see it: user/assistant turns only, plain text.
    sc-core has its own persona and memory, so a system prompt from the browser is dropped."""
    try:
        body = json.loads(raw)
    except ValueError:
        return raw  # sc-core answers bad JSON itself
    if not isinstance(body, dict) or not isinstance(body.get("messages"), list):
        return raw
    messages = []
    for m in body["messages"]:
        if not isinstance(m, dict) or m.get("role") not in ("user", "assistant"):
            continue
        content = m.get("content")
        if isinstance(content, list):
            content = "".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text")
        if not isinstance(content, str):
            continue
        text = CONTROL.sub("", content).strip()
        if text:
            messages.append({"role": m["role"], "content": text})
    body["messages"] = messages
    # The page keeps the conversation; "New chat" there must really start fresh, so sc-core uses only
    # what the page sent and doesn't replay the last half hour from its own log.
    body["sc_history"] = "client"
    return json.dumps(body).encode()


def load_token(path: Path, user: str) -> str:
    """The token on ``user``'s line of sc-core's token file (``user scopes token``)."""
    for raw in path.read_text(encoding="utf-8").splitlines():
        parts = raw.split()
        if len(parts) == 3 and parts[0] == user and "chat" in parts[1].split("+"):
            return parts[2]
    raise LookupError(f"no '{user} chat <token>' line in {path}")


def web_revision(web: Path) -> str:
    """Changes whenever a page file changes: index.html asks for athena.css/.mjs?v=<this>."""
    h = hashlib.sha256()
    for p in sorted(web.glob("*")):
        if p.is_file():
            h.update(p.name.encode())
            h.update(p.read_bytes())
    return h.hexdigest()[:12]


def meminfo(path: Path = Path("/proc/meminfo")) -> tuple[float, float] | None:
    """(used, total) in GB, used = total - available."""
    try:
        kv = {}
        for line in path.read_text().splitlines():
            k, _, v = line.partition(":")
            if v.strip():
                kv[k] = int(v.split()[0])
        total, avail = kv["MemTotal"], kv["MemAvailable"]
    except (OSError, KeyError, ValueError, IndexError):
        return None
    return (total - avail) / 1048576, total / 1048576


GPU_LOAD = ("devices/platform/gpu.0/load", "devices/platform/*.gpu/load", "devices/gpu.0/load")


def gpu_load(root: Path = Path("/sys")) -> float | None:
    """The Tegra GPU's busy share in percent (sysfs "load" is 0-1000), or None off a Jetson."""
    for pattern in GPU_LOAD:
        for f in sorted(root.glob(pattern)):
            try:
                v = int(f.read_text().strip())
            except (OSError, ValueError):
                continue
            if 0 <= v <= 1000:
                return v / 10
    return None


def temperature(root: Path = Path("/sys/class/thermal")) -> float | None:
    """The hottest thermal zone in °C (the Orin's CPU/GPU/SoC zones)."""
    best = None
    for zone in root.glob("thermal_zone*/temp"):
        try:
            with zone.open("rb") as f:
                raw = f.read()
            c = int((raw or b"").strip()) / 1000
        except (OSError, ValueError, TypeError, AttributeError):  # Tegra zones can answer EAGAIN
            continue
        if 0 < c < 150 and (best is None or c > best):
            best = c
    return best


DEFAULT_AVATAR = "models/lillith.vrm"


def gltf_json(path: Path) -> tuple[dict, int] | None:
    """A GLB's JSON chunk and where its binary chunk's data starts; None if it isn't a GLB."""
    try:
        with path.open("rb") as f:
            head = f.read(20)
            if len(head) < 20 or head[:4] != b"glTF" or head[16:20] != b"JSON":
                return None
            length = int.from_bytes(head[12:16], "little")
            if length > 64 << 20:
                return None
            gltf = json.loads(f.read(length))
        return (gltf, 20 + length + 8) if isinstance(gltf, dict) else None
    except (OSError, ValueError):
        return None


def vrm_meta(gltf: dict) -> tuple[str, dict]:
    """("0" or "1", the meta block) of a VRM; ("", {}) for a plain glTF."""
    ext = gltf.get("extensions") or {}
    if isinstance(ext.get("VRMC_vrm"), dict):
        return "1", ext["VRMC_vrm"].get("meta") or {}
    if isinstance(ext.get("VRM"), dict):
        return "0", ext["VRM"].get("meta") or {}
    return "", {}


def vrm_title(path: Path) -> tuple[str, str]:
    """(title, author) from a VRM's metadata (VRM 0.x or 1.0); ("", "") for a plain glTF."""
    got = gltf_json(path)
    if got is None:
        return "", ""
    _, meta = vrm_meta(got[0])
    authors = meta.get("authors")
    author = ", ".join(map(str, authors)) if isinstance(authors, list) else str(meta.get("author") or "")
    return str(meta.get("name") or meta.get("title") or ""), author


def vrm_licence(version: str, meta: dict) -> dict:
    """What a VRM's licence says about using it here: as anyone's avatar ("use"), with its textures
    made smaller ("modify"), plus a short line to show. Unknown counts as not allowed."""
    if version == "1":
        use = meta.get("avatarPermission") == "everyone"
        modify = meta.get("modification") in ("allowModification", "allowModificationRedistribution")
        credit = meta.get("creditNotation") == "required"
        name = "VRM licence 1.0"
    elif version == "0":
        use = meta.get("allowedUserName") == "Everyone"
        lic = str(meta.get("licenseName") or "")
        url = str(meta.get("otherPermissionUrl") or meta.get("otherLicenseUrl") or "")
        if "modification=" in url:
            modify = "modification=allow" in url
        else:
            modify = lic in ("CC0", "CC_BY", "CC_BY_NC", "CC_BY_SA", "CC_BY_NC_SA")
        credit = lic.startswith("CC_BY") or "credit=necessary" in url
        name = "VRoid Hub licence" if "hub.vroid.com/license" in url else (lic or "no licence named")
    else:
        return {"use": True, "modify": False, "credit": False, "text": "plain glTF (no VRM licence)"}
    bits = [name, "anyone may use it" if use else "NOT for anyone's use",
            "edits allowed" if modify else "no edits", "credit the author" if credit else "no credit needed"]
    return {"use": use, "modify": modify, "credit": credit, "text": ", ".join(bits)}


def vrm_thumbnail(path: Path) -> tuple[bytes, str] | None:
    """(image bytes, MIME type) of the picture in a VRM's metadata, read straight from the file."""
    got = gltf_json(path)
    if got is None:
        return None
    gltf, bin_at = got
    version, meta = vrm_meta(gltf)
    try:
        if version == "1":
            image = meta.get("thumbnailImage")
        elif version == "0":
            tex = meta.get("texture")
            image = gltf["textures"][tex]["source"] if isinstance(tex, int) and tex >= 0 else None
        else:
            return None
        if not isinstance(image, int):
            return None
        img = gltf["images"][image]
        view = gltf["bufferViews"][img["bufferView"]]
        size = int(view["byteLength"])
        if size > 8 << 20:
            return None
        with path.open("rb") as f:
            f.seek(bin_at + int(view.get("byteOffset", 0)))
            data = f.read(size)
    except (OSError, KeyError, IndexError, TypeError, ValueError):
        return None
    mime = img.get("mimeType") or ("image/png" if data[:4] == b"\x89PNG" else "image/jpeg")
    return (data, mime) if len(data) == size else None


def orb_preset(path: Path) -> dict | None:
    """A .orb preset: {"name", "design", "color", "glow"}; None if it isn't one."""
    try:
        if path.stat().st_size > ORB_MAX:
            return None
        j = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(j, dict):
        return None
    out = {k: j.get(k) for k in ("name", "design", "color", "glow")}
    if not all(isinstance(out[k], str) and out[k] for k in ("design", "color")):
        return None
    if not (isinstance(out["glow"], str) and re.fullmatch(r"#[0-9a-fA-F]{6}", out["glow"])):
        out["glow"] = "#6fcbff"
    if not isinstance(out["name"], str) or not out["name"].strip():
        out["name"] = path.stem.replace("-", " ").replace("_", " ").title()
    return out


def _avatar(url: str, p: Path, added: bool) -> dict:
    if p.suffix.lower() == ORB:
        orb = orb_preset(p) or {}
        return {"url": url, "name": orb.get("name") or p.stem.title(), "author": "Sentient Core", "kind": "orb",
                "mb": round(p.stat().st_size / 1048576, 1), "added": False,
                "licence": "Original design, drawn in 2D (no 3D model)", "thumb": False,
                "orb": {k: orb[k] for k in ("design", "color", "glow")} if orb else None}
    got = gltf_json(p)
    version, meta = vrm_meta(got[0]) if got else ("", {})
    title, author = vrm_title(p) if got else ("", "")
    thumb = vrm_thumbnail(p) if version else None
    return {"url": url, "name": title or p.stem.replace("-", " ").replace("_", " ").title(),
            "author": author, "kind": p.suffix.lower()[1:], "mb": round(p.stat().st_size / 1048576, 1),
            "added": added, "licence": vrm_licence(version, meta)["text"] if got else "",
            "thumb": bool(thumb and len(thumb[0]) <= THUMB_MAX)}


def added_dir(state: Path | None) -> Path | None:
    return state / "avatars" if state else None


def list_avatars(web: Path, state: Path | None = None) -> list[dict]:
    out = []
    for folder, prefix, added in ((web / "models", "models/", False), (added_dir(state), USER, True)):
        if folder is None or not folder.is_dir():
            continue
        for p in sorted(folder.glob("*")):
            kinds = (".vrm", ".glb", ORB) if not added else (".vrm", ".glb")
            if p.suffix.lower() not in kinds or p.name.startswith((".", "_")) or not p.is_file():
                continue
            if p.suffix.lower() == ORB and orb_preset(p) is None:
                continue
            out.append(_avatar(prefix + p.name, p, added))
    return out


def avatar_path(web: Path, state: Path | None, url: str) -> Path | None:
    """The file behind an avatar URL from list_avatars, or None (never anything outside the two folders)."""
    if url.startswith("models/"):
        root, name = web / "models", url[len("models/"):]
    elif url.startswith(USER) and state is not None:
        root, name = added_dir(state), url[len(USER):]
    else:
        return None
    kinds = (".vrm", ".glb", ORB) if url.startswith("models/") else (".vrm", ".glb")
    if not name or "/" in name or "\\" in name or name.startswith(".") or Path(name).suffix.lower() not in kinds:
        return None
    p = root / name
    if p.suffix.lower() == ORB and p.is_file() and orb_preset(p) is None:
        return None
    return p if p.is_file() else None


def chosen_avatar(web: Path, state: Path | None) -> str:
    """The avatar chosen on any screen (state/choice.json), if it is still there; else the default."""
    if state is not None:
        try:
            url = json.loads((state / "choice.json").read_text(encoding="utf-8")).get("avatar", "")
            if isinstance(url, str) and avatar_path(web, state, url):
                return url
        except (OSError, ValueError, AttributeError):
            pass
    return DEFAULT_AVATAR


def save_choice(state: Path, url: str) -> None:
    state.mkdir(parents=True, exist_ok=True)
    tmp = state / f".choice-{uuid.uuid4().hex}.tmp"
    tmp.write_text(json.dumps({"avatar": url}), encoding="utf-8")
    os.replace(tmp, state / "choice.json")


def safe_name(name: str) -> str:
    """A file name for an added avatar: letters, digits, - and _ only, ending .vrm."""
    stem = re.sub(r"[^A-Za-z0-9_-]+", "-", Path(name or "avatar").stem).strip("-_")[:48] or "avatar"
    return stem.lower() + ".vrm"


def check_vrm(path: Path) -> str | None:
    """Why a file can't be an added avatar, or None if it can."""
    got = gltf_json(path)
    if got is None:
        return "That isn't a VRM file (it should be a .vrm downloaded from VRoid Hub or similar)."
    gltf, _ = got
    version, meta = vrm_meta(gltf)
    if not version:
        return "That file is a 3D model but not a VRM avatar (no VRM data in it)."
    ext = gltf["extensions"]["VRMC_vrm" if version == "1" else "VRM"]
    bones = (ext.get("humanoid") or {}).get("humanBones")
    names = set(bones) if isinstance(bones, dict) else {b.get("bone") for b in bones or [] if isinstance(b, dict)}
    if not {"hips", "head", "leftUpperArm", "rightUpperArm"} <= names:
        return "That VRM has no humanoid skeleton, so it can't move or talk."
    if not vrm_licence(version, meta)["use"]:
        return "Its licence doesn't let just anyone use it as an avatar, so ATHENA won't add it."
    return None


def list_moves(web: Path) -> list[dict]:
    """moves/*.vrma, with the words for each from moves/moves.json ({"jump": ["jump", "hop"], ...});
    a move without words is asked for by its file name (dashes read as spaces)."""
    words: dict = {}
    try:
        words = json.loads((web / "moves" / "moves.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    out = []
    for p in sorted((web / "moves").glob("*.vrma")):
        name = p.stem
        if name.startswith((".", "_")):
            continue
        said = words.get(name) if isinstance(words.get(name), list) else []
        out.append({"name": name, "words": [str(w) for w in said] or [name.replace("-", " ")],
                    "hidden": name in ("idle", "talk")})
    return out


class AppStatus:
    """sc.apps probes, run in parallel and cached for APPS_TTL_S (several browsers may ask)."""

    def __init__(self, check=None):
        self._check = check
        self._lock = threading.Lock()
        self._at = 0.0
        self._value: dict | None = None

    def _run(self) -> dict:
        from sc import apps as A

        listed = A.listed()  # the same list as KEEP's, so both screens give the same count
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = dict(zip([a.id for a in listed],
                               pool.map(lambda a: (A.http_probe if a.port else A.unit_probe)(a), listed)))
        return A.check(listed, http=lambda a: results[a.id], unit=lambda a: results[a.id])

    def get(self) -> dict:
        with self._lock:
            if self._value is None or time.monotonic() - self._at > APPS_TTL_S:
                state = dict((self._check or self._run)())
                summary = state.pop("_summary", {})
                self._value = {
                    "apps": [{"id": k, **v} for k, v in state.items()],
                    "summary": summary.get("text", ""), "down": summary.get("down", []),
                }
                self._at = time.monotonic()
            return self._value


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, cfg: Config, handler: type[BaseHTTPRequestHandler], *, port: int | None = None,
                 tls: ssl.SSLContext | None = None, apps: AppStatus | None = None):
        self.cfg = cfg
        self.files: dict[str, tuple[float, bytes, bytes | None, str]] = {}  # rel -> (mtime, body, gz, etag)
        self.files_lock = threading.Lock()
        self.apps = apps or AppStatus()
        self.https = tls is not None
        super().__init__((cfg.host, cfg.port if port is None else port), handler)
        if tls is not None:
            # The handshake runs in the request's own thread (first read), so a slow or refusing
            # client can't hold up accept() for everyone else.
            self.socket = tls.wrap_socket(self.socket, server_side=True, do_handshake_on_connect=False)

    def handle_error(self, request, client_address) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (ssl.SSLError, ConnectionError, TimeoutError)):
            # Typically a browser that doesn't trust the local CA yet.
            log.info("%s: connection dropped: %s", client_address[0], exc)
            return
        super().handle_error(request, client_address)

    def file(self, rel: str, path: Path) -> tuple[bytes, bytes | None, str]:
        """(body, gzipped body or None, etag), cached until the file changes."""
        mtime = path.stat().st_mtime
        with self.files_lock:
            hit = self.files.get(rel)
            if hit and hit[0] == mtime:
                return hit[1], hit[2], hit[3]
        body = path.read_bytes()
        if rel == "index.html":
            body = body.replace(b"__REV__", web_revision(self.cfg.web).encode())
        gz = gzip.compress(body, 6) if path.suffix.lower() in COMPRESS and len(body) > 1024 else None
        if gz is not None and len(gz) >= len(body) * 0.95:
            gz = None
        etag = '"' + hashlib.sha256(body).hexdigest()[:20] + '"'
        with self.files_lock:
            self.files[rel] = (mtime, body, gz, etag)
        return body, gz, etag


class Handler(BaseHTTPRequestHandler):
    server: Server
    server_version = "sc-avatar"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    # Socket timeout, for idle keep-alive connections and for each write. The Orin's WiFi can send as
    # slowly as ~20 KB/s shared by a browser's 6 connections: a shorter timeout reset the connection
    # mid-file.
    timeout = 900

    # ── plumbing ──────────────────────────────────────────────────────────
    def log_message(self, fmt: str, *args) -> None:  # http.server's per-request noise
        pass

    def log_request(self, code="-", size="-") -> None:
        path = urlsplit(self.path).path
        try:
            status = int(code)
        except (TypeError, ValueError):
            status = 0
        quiet = ("/api/apps", "/api/status", "/api/models")
        if (path.startswith("/api/") and path not in quiet + ("/api/avatars", "/api/moves")) or status >= 400:
            log.info("%s %s %s %s", self.client_address[0], self.command, path, status or code)

    def do_GET(self) -> None:
        self._route()

    def do_HEAD(self) -> None:
        self._route()

    def do_POST(self) -> None:
        self._route()

    def _send(self, status: int, body: bytes, ctype: str, extra: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for name, value in (extra or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, payload: dict, extra: dict[str, str] | None = None) -> None:
        self._send(status, json.dumps(payload).encode(), "application/json",
                   {"Cache-Control": "no-store", **(extra or {})})

    def _error(self, status: int, code: str, message: str) -> None:
        self._json(status, {"error": {"message": message, "type": "invalid_request_error", "code": code}})

    def _body(self, limit: int) -> bytes | None:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0 or length > limit:
            self.close_connection = True
            self._error(413, "body_too_large", "Request body too large.")
            return None
        return self.rfile.read(length) if length else b""

    def _route(self) -> None:
        path = urlsplit(self.path).path
        try:
            if path == "/healthz":
                self._json(200, {"status": "ok"})
            elif path.startswith("/api/"):
                try:
                    self._api(path[len("/api/"):])
                except (BrokenPipeError, ConnectionResetError):
                    raise
                except Exception:  # one bad request must not drop the connection without an answer
                    log.exception("%s %s failed", self.command, path)
                    self.close_connection = True
                    self._json(500, {"error": {"message": "sc-avatar failed on this request (see its log).",
                                               "type": "server_error", "code": "internal"}})
            elif self.command == "POST":
                self.close_connection = True  # the body was not read
                self._error(405, "method_not_allowed", "Only /api/ takes POST.")
            elif path in ("/ca.crt", "/airi/ca.crt"):
                self._ca()
            elif path == "/airi" or path.startswith("/airi/"):
                self.send_response(301)  # the old AIRI page's address
                self.send_header("Location", "/")
                self.send_header("Content-Length", "0")
                self.end_headers()
            elif path in ("/", "/index.html") and self._elsewhere():
                self.send_response(302)
                self.send_header("Location", self.server.cfg.canonical)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", "0")
                self.end_headers()
            else:
                self._static(unquote(path.lstrip("/")))
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def _elsewhere(self) -> bool:
        """Is this page load at another address than SC_AVATAR_URL (and not asked to stay)?"""
        want = self.server.cfg.canonical
        if not want or self.command not in ("GET", "HEAD"):
            return False
        if "here" in parse_qs(urlsplit(self.path).query, keep_blank_values=True):
            return False
        u = urlsplit(want)
        scheme = "https" if self.server.https else "http"
        port = u.port or (443 if u.scheme == "https" else 80)
        host = (self.headers.get("Host") or "").lower()
        hname, _, hport = host.rpartition(":") if host.count(":") == 1 else (host, "", "")
        here_port = int(hport) if hport.isdigit() else (443 if scheme == "https" else 80)
        return not (u.scheme == scheme and (u.hostname or "") == hname and port == here_port)

    def _ca(self) -> None:
        ca = self.server.cfg.ca_cert
        if ca is None or not ca.is_file():
            self._error(404, "not_found", "No local CA here (deploy/v3/make-cert.sh makes one).")
            return
        self._send(200, ca.read_bytes(), "application/x-x509-ca-cert",
                   {"Content-Disposition": 'attachment; filename="sentient-core-ca.crt"', "Cache-Control": "no-cache"})

    # ── the page ──────────────────────────────────────────────────────────
    def _static(self, rel: str) -> None:
        if rel in ("", "index.html"):
            rel = "index.html"
        if rel.startswith(USER):
            target = avatar_path(self.server.cfg.web, self.server.cfg.state, rel)
            if target is None:
                self._error(404, "not_found", "No such file.")
                return
        else:
            root = self.server.cfg.web.resolve()
            target = (root / rel).resolve()
            if root not in target.parents or not target.is_file() or target.name.startswith("."):
                self._error(404, "not_found", "No such file.")
                return
        cache = "public, max-age=86400" if rel.startswith(LONG_CACHE) else "no-cache"
        ctype = TYPES.get(target.suffix.lower(), "application/octet-stream")
        st = target.stat()
        if st.st_size > STREAM_OVER and rel != "index.html":
            self._stream(target, st, ctype, cache)
            return
        body, gz, etag = self.server.file(rel, target)
        extra = {"ETag": etag, "Cache-Control": cache, "X-Content-Type-Options": "nosniff"}
        if gz is not None:
            extra["Vary"] = "Accept-Encoding"
        if etag in (self.headers.get("If-None-Match") or ""):
            self._not_modified(extra)
            return
        if gz is not None and "gzip" in (self.headers.get("Accept-Encoding") or ""):
            extra["Content-Encoding"] = "gzip"
            body = gz
        self._send(200, body, ctype, extra)

    def _not_modified(self, extra: dict[str, str]) -> None:
        self.send_response(304)
        for k, v in extra.items():
            self.send_header(k, v)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _stream(self, path: Path, st: os.stat_result, ctype: str, cache: str) -> None:
        """A big file (an avatar) straight from disk, 256 KB at a time: never held in RAM or gzipped
        (VRM textures are already compressed images)."""
        etag = f'"{st.st_size:x}-{st.st_mtime_ns:x}"'
        extra = {"ETag": etag, "Cache-Control": cache, "X-Content-Type-Options": "nosniff"}
        if etag in (self.headers.get("If-None-Match") or ""):
            self._not_modified(extra)
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(st.st_size))
        for k, v in extra.items():
            self.send_header(k, v)
        self.end_headers()
        if self.command == "HEAD":
            return
        with path.open("rb") as f:
            while chunk := f.read(256 << 10):
                self.wfile.write(chunk)

    # ── the API ───────────────────────────────────────────────────────────
    def _api(self, endpoint: str) -> None:
        method = self.command
        if (method, endpoint) == ("POST", "avatars/upload"):
            self._upload()  # streamed to disk, not read into memory first
            return
        limit = MAX_AUDIO if endpoint == "transcribe" else MAX_BODY
        body = self._body(limit) if method == "POST" else b""
        if body is None:
            return
        if (method, endpoint) == ("POST", "chat"):
            self._proxy("POST", "/v1/chat/completions", clean_chat(body))
        elif (method, endpoint) == ("POST", "speech"):
            self._proxy("POST", "/v1/audio/speech", body)
        elif (method, endpoint) == ("POST", "transcribe"):
            self._transcribe(body)
        elif endpoint == "models" and method in ("GET", "POST"):
            self._picker(method, body)
        elif (method, endpoint) == ("GET", "apps"):
            self._json(200, self.server.apps.get())
        elif (method, endpoint) == ("GET", "status"):
            self._status()
        elif (method, endpoint) == ("GET", "avatars"):
            cfg = self.server.cfg
            self._json(200, {"avatars": list_avatars(cfg.web, cfg.state), "default": chosen_avatar(cfg.web, cfg.state),
                             "can_add": self._state_ok()})
        elif (method, endpoint) == ("POST", "avatar"):
            self._choose(body)
        elif (method, endpoint) == ("GET", "avatar-thumb"):
            self._thumb()
        elif (method, endpoint) == ("POST", "avatars/remove"):
            self._remove(body)
        elif (method, endpoint) == ("GET", "moves"):
            self._json(200, {"moves": list_moves(self.server.cfg.web)})
        else:
            self._error(404, "not_found", f"{method} /api/{endpoint} is not here.")

    # ── avatars ───────────────────────────────────────────────────────────
    def _state_ok(self) -> bool:
        """Whether there is somewhere to keep added avatars and the choice."""
        state = self.server.cfg.state
        if state is None:
            return False
        try:
            (state / "avatars").mkdir(parents=True, exist_ok=True)
        except OSError:
            return False
        return os.access(state / "avatars", os.W_OK)

    def _url_from(self, body: bytes) -> str | None:
        try:
            url = json.loads(body or b"{}").get("url")
        except (ValueError, AttributeError):
            url = None
        if not isinstance(url, str) or avatar_path(self.server.cfg.web, self.server.cfg.state, url) is None:
            self._error(400, "no_such_avatar", "That avatar isn't here.")
            return None
        return url

    def _choose(self, body: bytes) -> None:
        url = self._url_from(body)
        if url is None:
            return
        state = self.server.cfg.state
        if not self._state_ok():
            self._json(200, {"avatar": url, "saved": False})  # the page keeps it in the browser instead
            return
        save_choice(state, url)
        log.info("avatar chosen: %s", url)
        self._json(200, {"avatar": url, "saved": True})

    def _thumb(self) -> None:
        from urllib.parse import parse_qs
        url = (parse_qs(urlsplit(self.path).query).get("url") or [""])[0]
        path = avatar_path(self.server.cfg.web, self.server.cfg.state, url)
        thumb = vrm_thumbnail(path) if path else None
        if thumb is None or len(thumb[0]) > THUMB_MAX:
            self._error(404, "not_found", "No picture in that avatar.")
            return
        self._send(200, thumb[0], thumb[1], {"Cache-Control": "public, max-age=86400",
                                             "X-Content-Type-Options": "nosniff"})

    def _upload(self) -> None:
        from urllib.parse import parse_qs
        try:
            length = int(self.headers.get("Content-Length") or -1)
        except ValueError:
            length = -1
        if length <= 0 or length > MAX_AVATAR:
            self.close_connection = True
            self._error(413, "too_large", f"An avatar can be up to {MAX_AVATAR >> 20} MB (and needs a size).")
            return
        cfg = self.server.cfg
        folder = added_dir(cfg.state)
        if folder is None or not self._state_ok():
            self.close_connection = True
            self._error(503, "no_storage", "This ATHENA has nowhere to keep added avatars (SC_AVATAR_STATE).")
            return
        if sum(1 for p in folder.glob("*.vrm")) >= MAX_ADDED:
            self.close_connection = True
            self._error(409, "too_many", f"{MAX_ADDED} added avatars is the limit; remove one first.")
            return
        if shutil.disk_usage(folder).free - length < MIN_FREE:
            self.close_connection = True
            self._error(507, "disk_full", "Not enough free disk space for that avatar.")
            return
        name = safe_name((parse_qs(urlsplit(self.path).query).get("name") or ["avatar.vrm"])[0])
        part = folder / f".upload-{uuid.uuid4().hex}.part"
        try:
            left = length
            with part.open("wb") as f:
                while left:
                    chunk = self.rfile.read(min(left, 256 << 10))
                    if not chunk:
                        raise ConnectionError("upload cut short")
                    f.write(chunk)
                    left -= len(chunk)
            why = check_vrm(part)
            if why:
                self._error(400, "not_an_avatar", why)
                return
            dest, n = folder / name, 2
            while dest.exists():
                dest, n = folder / f"{Path(name).stem}-{n}.vrm", n + 1
            os.replace(part, dest)
        except (ConnectionError, TimeoutError):
            self.close_connection = True
            raise
        finally:
            part.unlink(missing_ok=True)
        log.info("avatar added: %s (%.1f MB)", dest.name, length / 1048576)
        self._json(200, {"avatar": _avatar(USER + dest.name, dest, True)})

    def _remove(self, body: bytes) -> None:
        url = self._url_from(body)
        if url is None:
            return
        if not url.startswith(USER):
            self._error(403, "shipped_avatar", "The avatars that come with ATHENA can't be removed here.")
            return
        cfg = self.server.cfg
        was_chosen = chosen_avatar(cfg.web, cfg.state) == url
        avatar_path(cfg.web, cfg.state, url).unlink()
        if was_chosen:
            save_choice(cfg.state, DEFAULT_AVATAR)
        log.info("avatar removed: %s", url)
        self._json(200, {"removed": url, "default": chosen_avatar(cfg.web, cfg.state)})

    def _status(self) -> None:
        cfg = self.server.cfg
        core = False
        try:
            conn = http.client.HTTPConnection(cfg.core_host, cfg.core_port, timeout=3)
            conn.request("GET", "/healthz")
            core = conn.getresponse().status == 200
            conn.close()
        except OSError:
            pass
        out: dict = {"core": core, "keep_url": cfg.keep_url, "user": cfg.user}
        mem = meminfo()
        if mem:
            out["mem_used_gb"], out["mem_total_gb"] = round(mem[0], 2), round(mem[1], 2)
        t = temperature()
        if t is not None:
            out["temp_c"] = round(t, 1)
        g = gpu_load()
        if g is not None:
            out["gpu_pct"] = round(g, 1)
        self._json(200, out)

    def _picker(self, method: str, body: bytes) -> None:
        cfg = self.server.cfg
        conn = http.client.HTTPConnection(cfg.picker_host, cfg.picker_port, timeout=10)
        try:
            if method == "POST":
                conn.request("POST", "/use", body=body, headers={"Content-Type": "application/json"})
            else:
                conn.request("GET", "/models")
            resp = conn.getresponse()
            self._send(resp.status, resp.read(), "application/json", {"Cache-Control": "no-store"})
        except OSError as exc:
            log.warning("sc-model-picker did not answer: %s", exc)
            self._json(502, {"error": {"message": "The model picker (sc-model-picker) is not answering.",
                                       "type": "server_error", "code": "picker_unreachable"}})
        finally:
            conn.close()

    def _transcribe(self, body: bytes) -> None:
        """OpenAI-style transcription: the multipart 'file' (any format the browser recorded), converted
        to 16 kHz mono WAV by ffmpeg, transcribed by sc-stt. Answers {"text": ...}."""
        ctype = self.headers.get("Content-Type") or ""
        audio = body
        if ctype.startswith("multipart/"):
            msg = BytesParser(policy=email_policy).parsebytes(
                b"Content-Type: " + ctype.encode("latin-1") + b"\r\nMIME-Version: 1.0\r\n\r\n" + body)
            audio = next((p.get_payload(decode=True) for p in msg.iter_parts()
                          if p.get_param("name", header="content-disposition") == "file"), b"") or b""
        if not audio:
            self._error(400, "no_audio", "No audio file in the request.")
            return
        try:
            wav = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", "pipe:0", "-t", "30", "-ac", "1",
                                  "-ar", "16000", "-f", "wav", "-acodec", "pcm_s16le", "pipe:1"],
                                 input=audio, capture_output=True, timeout=30, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            log.warning("ffmpeg failed: %s", exc)
            self._error(500, "convert_failed", "The recording could not be converted.")
            return
        if wav.returncode or len(wav.stdout) <= 44:
            self._error(400, "bad_audio", "The recording could not be decoded.")
            return
        boundary = uuid.uuid4().hex
        form = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"response_format\"\r\n\r\njson\r\n"
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"speech.wav\"\r\n"
                f"Content-Type: audio/wav\r\n\r\n").encode() + wav.stdout + f"\r\n--{boundary}--\r\n".encode()
        cfg = self.server.cfg
        conn = http.client.HTTPConnection(cfg.stt_host, cfg.stt_port, timeout=60)
        try:
            conn.request("POST", "/inference", body=form,
                         headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
            resp = conn.getresponse()
            data = json.loads(resp.read() or b"{}")
            if resp.status != 200:
                raise ValueError(f"sc-stt answered {resp.status}: {data}")
        except (OSError, ValueError) as exc:
            log.warning("sc-stt did not transcribe: %s", exc)
            self._json(502, {"error": {"message": "Speech recognition is not answering.", "type": "server_error",
                                       "code": "stt_unreachable"}})
            return
        finally:
            conn.close()
        text = " ".join(str(data.get("text", "")).split())
        if re.fullmatch(r"[\[(][^\])]*[\])]", text):  # whisper's "[BLANK_AUDIO]", "(wind blowing)"
            text = ""
        log.info("transcribed %d bytes of audio: %d characters", len(audio), len(text))
        self._json(200, {"text": text})

    def _proxy(self, method: str, path: str, body: bytes) -> None:
        cfg = self.server.cfg
        conn = http.client.HTTPConnection(cfg.core_host, cfg.core_port, timeout=300)
        try:
            headers = {"Authorization": "Bearer " + cfg.token, "Accept": self.headers.get("Accept") or "*/*"}
            if method == "POST":
                headers["Content-Type"] = self.headers.get("Content-Type") or "application/json"
            try:
                conn.request(method, path, body=body if method == "POST" else None, headers=headers)
                resp = conn.getresponse()
            except OSError as exc:
                log.warning("sc-core did not answer %s %s: %s", method, path, exc)
                self._json(502, {"error": {"message": "Cortana (sc-core) is not answering.", "type": "server_error",
                                           "code": "core_unreachable"}})
                return
            ctype = resp.getheader("Content-Type") or "application/octet-stream"
            extra = {"Cache-Control": "no-store"}
            for name in ("X-SC-Turn-Id", "X-Sample-Rate"):
                value = resp.getheader(name)
                if value:
                    extra[name] = value
            if "text/event-stream" not in ctype:
                self._send(resp.status, resp.read(), ctype, extra)
                return
            # A streamed reply: pass each piece on as it arrives, then close (no length known).
            self.send_response(resp.status)
            self.send_header("Content-Type", ctype)
            for name, value in extra.items():
                self.send_header(name, value)
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            while True:
                chunk = resp.read1(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        finally:
            conn.close()  # if the browser went away mid-reply, sc-core sees it and stops the turn


def make_server(cfg: Config, *, port: int | None = None, tls: ssl.SSLContext | None = None,
                apps: AppStatus | None = None) -> Server:
    return Server(cfg, Handler, port=port, tls=tls, apps=apps)


def tls_context(cert: Path, key: Path) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(str(cert), str(key))
    return ctx


def _hostport(value: str, default_host: str = "127.0.0.1") -> tuple[str, int]:
    host, _, port = value.rpartition(":")
    return host or default_host, int(port)


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stdout)
    env = os.environ
    web = Path(env.get("SC_AVATAR_DIR") or WEB)
    if not (web / "index.html").is_file():
        log.error("no ATHENA page at %s (index.html missing)", web)
        sys.exit(CONFIG_ERROR)
    user = env.get("SC_AVATAR_USER", "jack")
    tokens = Path(env.get("SC_AVATAR_TOKENS", "/etc/sc/tokens"))
    try:
        token = load_token(tokens, user)
    except (OSError, LookupError) as exc:
        log.error("can't get %s's token: %s", user, exc)
        sys.exit(CONFIG_ERROR)
    core = _hostport(env.get("SC_AVATAR_CORE", "127.0.0.1:8770"))
    stt = _hostport(env.get("SC_AVATAR_STT", "127.0.0.1:18081"))
    picker = _hostport(env.get("SC_AVATAR_PICKER", "127.0.0.1:8773"))
    state = env.get("SC_AVATAR_STATE") or env.get("STATE_DIRECTORY", "").split(":")[0]
    cfg = Config(web=web, token=token, host=env.get("SC_AVATAR_HOST", "0.0.0.0"),
                 port=int(env.get("SC_AVATAR_PORT", "8780")), core_host=core[0], core_port=core[1], user=user,
                 stt_host=stt[0], stt_port=stt[1], picker_host=picker[0], picker_port=picker[1],
                 keep_url=env.get("SC_AVATAR_KEEP", "http://192.168.1.143/keep-home/orin"),
                 ca_cert=Path(env.get("SC_AVATAR_CA", "/etc/sc/tls/ca.crt")),
                 canonical=env.get("SC_AVATAR_URL", "").strip(),
                 state=Path(state) if state else None)
    apps = AppStatus()
    servers = [make_server(cfg, apps=apps)]
    log.info("sc-avatar: ATHENA on http://%s:%d/ (sc-core %s:%d, talking as %s)", cfg.host, cfg.port,
             cfg.core_host, cfg.core_port, user)
    tls_port = env.get("SC_AVATAR_TLS_PORT", "").strip()
    if tls_port:
        cert = Path(env.get("SC_AVATAR_TLS_CERT", "/etc/sc/tls/server.crt"))
        key = Path(env.get("SC_AVATAR_TLS_KEY", "/etc/sc/tls/server.key"))
        try:
            servers.append(make_server(cfg, port=int(tls_port), tls=tls_context(cert, key), apps=apps))
            log.info("sc-avatar: https://%s:%s/ (certificate %s)", cfg.host, tls_port, cert)
        except (OSError, ssl.SSLError, ValueError) as exc:
            # Plain HTTP still works; the microphone needs the certificate (deploy/v3/make-cert.sh).
            log.warning("HTTPS on :%s not started (%s): plain HTTP only", tls_port, exc)
    for extra in servers[1:]:
        threading.Thread(target=extra.serve_forever, name="https", daemon=True).start()
    try:
        servers[0].serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        for s in servers:
            s.server_close()
