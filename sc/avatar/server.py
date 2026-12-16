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
    /api/avatars      GET -> the models in web/models (.vrm / .glb), named from their VRM metadata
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
"""

from __future__ import annotations

import gzip
import hashlib
import http.client
import json
import logging
import os
import re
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
from urllib.parse import unquote, urlsplit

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
    ".vrm": "model/gltf-binary", ".vrma": "model/gltf-binary",
    ".woff2": "font/woff2", ".txt": "text/plain; charset=utf-8", ".md": "text/plain; charset=utf-8",
}
COMPRESS = {".html", ".js", ".mjs", ".css", ".json", ".svg", ".txt", ".md", ".glb", ".vrm", ".vrma"}
# Big files that change only with a release: the browser may reuse them for a day without asking.
# moves/ is not one: a reworked move must show on the next page load (the ETag makes the check a 304).
LONG_CACHE = ("vendor/", "models/")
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


def vrm_title(path: Path) -> tuple[str, str]:
    """(title, author) from a VRM's metadata (VRM 0.x or 1.0); ("", "") for a plain glTF."""
    try:
        with path.open("rb") as f:
            head = f.read(20)
            if head[:4] != b"glTF":
                return "", ""
            length = int.from_bytes(head[12:16], "little")
            gltf = json.loads(f.read(length))
    except (OSError, ValueError):
        return "", ""
    ext = gltf.get("extensions", {})
    meta = (ext.get("VRMC_vrm") or {}).get("meta") or (ext.get("VRM") or {}).get("meta") or {}
    authors = meta.get("authors")
    author = ", ".join(authors) if isinstance(authors, list) else str(meta.get("author") or "")
    return str(meta.get("name") or meta.get("title") or ""), author


def list_avatars(web: Path) -> list[dict]:
    out = []
    for p in sorted((web / "models").glob("*")):
        if p.suffix.lower() not in (".vrm", ".glb") or p.name.startswith((".", "_")):
            continue
        title, author = vrm_title(p)
        out.append({"url": f"models/{p.name}", "name": title or p.stem.replace("-", " ").replace("_", " ").title(),
                    "author": author, "kind": p.suffix.lower()[1:], "mb": round(p.stat().st_size / 1048576, 1)})
    return out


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

    HIDDEN = frozenset({"avatar", "avatar_mic"})  # this screen itself

    def __init__(self, check=None):
        self._check = check
        self._lock = threading.Lock()
        self._at = 0.0
        self._value: dict | None = None

    def _run(self) -> dict:
        from sc import apps as A

        listed = tuple(a for a in A.APPS if a.id not in self.HIDDEN)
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
            else:
                self._static(unquote(path.lstrip("/")))
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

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
        root = self.server.cfg.web.resolve()
        target = (root / rel).resolve()
        if root not in target.parents or not target.is_file() or target.name.startswith("."):
            self._error(404, "not_found", "No such file.")
            return
        body, gz, etag = self.server.file(rel, target)
        cache = "public, max-age=86400" if rel.startswith(LONG_CACHE) else "no-cache"
        extra = {"ETag": etag, "Cache-Control": cache, "X-Content-Type-Options": "nosniff"}
        if gz is not None:
            extra["Vary"] = "Accept-Encoding"
        if etag in (self.headers.get("If-None-Match") or ""):
            self.send_response(304)
            for k, v in extra.items():
                self.send_header(k, v)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        ctype = TYPES.get(target.suffix.lower(), "application/octet-stream")
        if gz is not None and "gzip" in (self.headers.get("Accept-Encoding") or ""):
            extra["Content-Encoding"] = "gzip"
            body = gz
        self._send(200, body, ctype, extra)

    # ── the API ───────────────────────────────────────────────────────────
    def _api(self, endpoint: str) -> None:
        method = self.command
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
            self._json(200, {"avatars": list_avatars(self.server.cfg.web), "default": DEFAULT_AVATAR})
        elif (method, endpoint) == ("GET", "moves"):
            self._json(200, {"moves": list_moves(self.server.cfg.web)})
        else:
            self._error(404, "not_found", f"{method} /api/{endpoint} is not here.")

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
    cfg = Config(web=web, token=token, host=env.get("SC_AVATAR_HOST", "0.0.0.0"),
                 port=int(env.get("SC_AVATAR_PORT", "8780")), core_host=core[0], core_port=core[1], user=user,
                 stt_host=stt[0], stt_port=stt[1], picker_host=picker[0], picker_port=picker[1],
                 keep_url=env.get("SC_AVATAR_KEEP", "http://192.168.1.143/keep-home/orin"),
                 ca_cert=Path(env.get("SC_AVATAR_CA", "/etc/sc/tls/ca.crt")))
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
