"""sc-avatar's HTTP server (standard library only: http.server and http.client).

    /                 -> redirect to /airi/
    /airi/...         -> the AIRI build (precompressed .gz copies are used when the browser
                         accepts gzip; unknown extension-less paths get the app, for its router)
    /airi/sc-shim.js  -> shim.js (insecure-context fill-ins + first-visit AIRI settings)
    /airi/ca.crt      -> the local CA certificate (deploy/v3/make-cert.sh), to install on a phone or PC
    /airi/v1/...      -> sc-core on loopback, with the configured person's token added:
                         POST chat/completions (streamed), POST audio/speech, GET models.
                         GET audio/voices is answered here. POST audio/transcriptions (the browser
                         microphone, HTTPS only in browsers) goes through ffmpeg to sc-stt.
                         Nothing else is passed on.
    /healthz          -> {"status": "ok"}

Environment (sc-avatar.service sets these):
    SC_AVATAR_DIR     the AIRI build (default /opt/sc/airi); must contain index.html
    SC_AVATAR_HOST    bind address (default 0.0.0.0: any browser on the LAN)
    SC_AVATAR_PORT    default 8780
    SC_AVATAR_CORE    sc-core's host:port (default 127.0.0.1:8770)
    SC_AVATAR_TOKENS  sc-core's token file (default /etc/sc/tokens)
    SC_AVATAR_USER    whose token the avatar talks with (default jack): memory is that person's
    SC_AVATAR_VOICE   the voice name AIRI shows (default alba); sc-core speaks with its own Piper voice
    SC_AVATAR_STT     sc-stt's (whisper-server) host:port (default 127.0.0.1:18081)
    SC_AVATAR_TLS_PORT  also serve HTTPS on this port (e.g. 8781), with SC_AVATAR_TLS_CERT and
                      SC_AVATAR_TLS_KEY (default /etc/sc/tls/server.{crt,key}). Browsers only allow the
                      microphone on HTTPS. Plain HTTP on SC_AVATAR_PORT keeps working.
    SC_AVATAR_CA      the CA certificate offered at /airi/ca.crt (default /etc/sc/tls/ca.crt)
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
import uuid
from dataclasses import dataclass
from email.parser import BytesParser
from email.policy import default as email_policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

log = logging.getLogger("sc.avatar")

BASE = "/airi/"
API = BASE + "v1/"
SHIM = BASE + "sc-shim.js"
MAX_BODY = 1 << 20
MAX_AUDIO = 10 << 20  # one spoken turn: a few hundred KB of webm/opus, at most ~1 MB of WAV
CONFIG_ERROR = 78  # systemd: RestartPreventExitStatus=78
# The sc-core endpoints the page may reach. Everything else under /airi/v1/ is a 404.
PROXIED = frozenset({("POST", "chat/completions"), ("POST", "audio/speech"), ("GET", "models")})
TYPES = {
    ".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
    ".json": "application/json", ".map": "application/json", ".webmanifest": "application/manifest+json",
    ".svg": "image/svg+xml", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".webp": "image/webp", ".gif": "image/gif", ".ico": "image/x-icon", ".avif": "image/avif",
    ".wasm": "application/wasm", ".woff2": "font/woff2", ".woff": "font/woff", ".ttf": "font/ttf",
    ".otf": "font/otf", ".mp3": "audio/mpeg", ".wav": "audio/wav", ".ogg": "audio/ogg",
    ".mp4": "video/mp4", ".webm": "video/webm", ".txt": "text/plain; charset=utf-8",
    ".md": "text/plain; charset=utf-8",
}
# The previous build's index.html sent insecure contexts away to its old text chat.
INSECURE_REDIRECT = re.compile(
    r"(?:<!-- Orin candidate needs HTTPS[^>]*-->\s*)?<script>\s*if \(!window\.isSecureContext\)[^<]*</script>\s*")
FALLBACK_MODEL = "cortana"
ASSISTANT_NAME = "Cortana"  # sc-core's persona; AIRI labels replies "AIRI" by default
# Fixes to the AIRI build, applied as a file is served (the build on disk stays as restored).
# A fix whose text isn't found exactly once is skipped with a warning, never half-applied.
PATCHES: dict[str, list[tuple[str, str]]] = {
    "assets/auxiliary-DNBG2ed9.js": [
        # AIRI's chat drops stream pieces that are only whitespace from the reply it shows (not from
        # what it speaks), so Gemma's "parameters" "," " " "Jack" showed as "parameters,Jack".
        ("if (speechOnly.trim()) {", "if (speechOnly.trim() || (speechOnly && buildingMessage.content)) {"),
        # The name over each reply (English strings; every other language falls back to them).
        ('"airi": "AIRI",', f'"airi": "{ASSISTANT_NAME}",'),
    ],
    "assets/pages-CuW_ZXIP.js": [
        # The top-corner "Sign in" button and the phone drawer's account row open AIRI's cloud
        # sign-in, which this avatar doesn't use (it talks to sc-core). Hidden, not removed.
        ('title: "Sign in",\n\t\t\t\ttype: "button",',
         'title: "Sign in",\n\t\t\t\tstyle: { display: "none" },\n\t\t\t\ttype: "button",'),
        ('onClick: _cache[0] || (_cache[0] = ($event) => openPanel("account"))',
         ('style: { display: "none" },\n\t\t\t\t\t\t\t'
          'onClick: _cache[0] || (_cache[0] = ($event) => openPanel("account"))')),
    ],
}
# Changes whenever PATCHES do. Browsers that cached a file before it was patched (assets/ used to be
# served "immutable") refetch it once when they see a new revision: shim.js does that.
PATCH_REV = hashlib.sha256(json.dumps(PATCHES, sort_keys=True).encode()).hexdigest()[:12]
# AIRI wraps each user turn as "[YYYY-MM-DD HH:MM] text\n[Context]\n- source: ..." where the context
# carries AIRI's own runtime prompt (its <|ACT {...}|> emotion tokens, emoji rules). sc-core has its
# own persona and memory: it gets the person's words only, and AIRI's control tokens never reach it.
STAMP = re.compile(r"^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}\] ")
CONTEXT = "\n[Context]\n"
CONTROL = re.compile(r"<\|[A-Z_]+(?:[ :][^|>]*)?\|?>")


@dataclass(frozen=True)
class Config:
    dist: Path
    token: str  # never logged
    host: str = "0.0.0.0"
    port: int = 8780
    core_host: str = "127.0.0.1"
    core_port: int = 8770
    user: str = "jack"
    voice: str = "alba"
    stt_host: str = "127.0.0.1"
    stt_port: int = 18081
    ca_cert: Path | None = None


def human_text(text: str, role: str) -> str:
    """What the person said (user) or the reply's words (assistant), without AIRI's wrapping."""
    if role == "user":
        cut = text.find(CONTEXT)
        if cut >= 0:
            text = text[:cut]
        text = STAMP.sub("", text, count=1)
    return CONTROL.sub("", text).strip()


def clean_chat(raw: bytes) -> bytes:
    """AIRI's chat request as sc-core should see it: no system prompt, plain turns."""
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
        text = human_text(content, m["role"])
        if text:
            messages.append({"role": m["role"], "content": text})
    body["messages"] = messages
    return json.dumps(body).encode()


def load_token(path: Path, user: str) -> str:
    """The token on ``user``'s line of sc-core's token file (``user scopes token``)."""
    for raw in path.read_text(encoding="utf-8").splitlines():
        parts = raw.split()
        if len(parts) == 3 and parts[0] == user and "chat" in parts[1].split("+"):
            return parts[2]
    raise LookupError(f"no '{user} chat <token>' line in {path}")


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, cfg: Config, handler: type[BaseHTTPRequestHandler], *, port: int | None = None,
                 tls: ssl.SSLContext | None = None):
        self.cfg = cfg
        self.shim = Path(__file__).with_name("shim.js").read_bytes()
        self.model: str | None = None  # sc-core's model id, asked for once it answers
        self.patched: dict[str, tuple[bytes, bytes]] = {}  # rel -> (body, gzipped body)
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


class Handler(BaseHTTPRequestHandler):
    server: Server
    server_version = "sc-avatar"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    # Socket timeout, for idle keep-alive connections and for each write. The Orin's WiFi can send as
    # slowly as ~20 KB/s shared by a browser's 6 connections: one 256 KB write then takes minutes, and a
    # shorter timeout reset the connection mid-file ("Failed to fetch", AIRI's "Startup failed").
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
        if path.startswith(API) or status >= 400:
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

    def _route(self) -> None:
        path = urlsplit(self.path).path
        try:
            if path in ("/", "/airi"):
                self.send_response(302)
                self.send_header("Location", BASE)
                self.send_header("Content-Length", "0")
                self.end_headers()
            elif path == "/healthz":
                self._json(200, {"status": "ok"})
            elif path.startswith(API):
                self._api(path[len(API):])
            elif self.command == "POST":
                self.close_connection = True  # the body was not read
                self._error(405, "method_not_allowed", "Only /airi/v1/ takes POST.")
            elif path == SHIM:
                self._send(200, self.server.shim, TYPES[".js"], {"Cache-Control": "no-cache"})
            elif path == BASE + "ca.crt":
                ca = self.server.cfg.ca_cert
                if ca is None or not ca.is_file():
                    self._error(404, "not_found", "No local CA here (deploy/v3/make-cert.sh makes one).")
                else:
                    self._send(200, ca.read_bytes(), "application/x-x509-ca-cert",
                               {"Content-Disposition": 'attachment; filename="sentient-core-ca.crt"',
                                "Cache-Control": "no-cache"})
            elif path.startswith(BASE):
                self._static(unquote(path[len(BASE):]))
            else:
                self._error(404, "not_found", "Not here: the avatar is at /airi/.")
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    # ── the app ───────────────────────────────────────────────────────────
    def _model(self) -> str:
        if self.server.model is None:
            try:
                conn = http.client.HTTPConnection(self.server.cfg.core_host, self.server.cfg.core_port, timeout=3)
                conn.request("GET", "/v1/models", headers={"Authorization": "Bearer " + self.server.cfg.token})
                data = json.loads(conn.getresponse().read())
                conn.close()
                self.server.model = str(data["data"][0]["id"])
            except (OSError, ValueError, LookupError, TypeError):
                return FALLBACK_MODEL  # sc-core not up yet: ask again next time
        return self.server.model

    def _index(self) -> None:
        html = (self.server.cfg.dist / "index.html").read_text(encoding="utf-8")
        html = INSECURE_REDIRECT.sub("", html, count=1)
        conf = json.dumps({"model": self._model(), "voice": self.server.cfg.voice, "user": self.server.cfg.user,
                           "patched": sorted(BASE + rel for rel in PATCHES), "patchRev": PATCH_REV})
        conf = conf.replace("<", "\\u003c")
        inject = f'<script>window.__SC_AVATAR__={conf}</script><script src="{SHIM}"></script>'
        html = html.replace("<head>", "<head>\n    " + inject, 1)
        self._send(200, html.encode("utf-8"), TYPES[".html"], {"Cache-Control": "no-cache"})

    def _static(self, rel: str) -> None:
        if rel in ("", "index.html"):
            self._index()
            return
        root = self.server.cfg.dist.resolve()
        target = (root / rel).resolve()
        if root not in target.parents or not target.is_file():
            if "." not in rel.rsplit("/", 1)[-1]:
                self._index()  # a client-side route such as /airi/settings/modules
            else:
                self._error(404, "not_found", "No such file.")
            return
        ctype = TYPES.get(target.suffix.lower(), "application/octet-stream")
        patched = patched_asset(self.server, rel, target)
        if patched is not None:
            gzipped = "gzip" in (self.headers.get("Accept-Encoding") or "")
            extra = {"Cache-Control": "no-cache", "Vary": "Accept-Encoding", "X-Content-Type-Options": "nosniff"}
            if gzipped:
                extra["Content-Encoding"] = "gzip"
            self._send(200, patched[1] if gzipped else patched[0], ctype, extra)
            return
        gz = target.with_name(target.name + ".gz")
        has_gz = gz.is_file()
        use_gz = has_gz and "gzip" in (self.headers.get("Accept-Encoding") or "")
        src = gz if use_gz else target
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(src.stat().st_size))
        self.send_header("X-Content-Type-Options", "nosniff")
        if use_gz:
            self.send_header("Content-Encoding", "gzip")
        if has_gz:
            self.send_header("Vary", "Accept-Encoding")
        # Files under assets/ carry a content hash in their name; the rest may change.
        cache = "public, max-age=31536000, immutable" if rel.startswith("assets/") else "no-cache"
        self.send_header("Cache-Control", cache)
        self.end_headers()
        if self.command != "HEAD":
            with src.open("rb") as f:
                shutil.copyfileobj(f, self.wfile, 64 * 1024)

    # ── sc-core ───────────────────────────────────────────────────────────
    def _api(self, endpoint: str) -> None:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        limit = MAX_AUDIO if endpoint == "audio/transcriptions" else MAX_BODY
        if length < 0 or length > limit:
            self.close_connection = True
            self._error(413, "body_too_large", "Request body too large.")
            return
        body = self.rfile.read(length) if length else b""
        method = self.command
        if method == "POST" and endpoint == "audio/transcriptions":
            self._transcribe(body)
            return
        if method == "GET" and endpoint == "audio/voices":
            name = self.server.cfg.voice
            self._json(200, {"voices": [{"id": name, "name": f"{name.title()} (Piper, on the Orin)"}]})
            return
        if (method, endpoint) not in PROXIED:
            self._error(404, "not_found", f"{method} /v1/{endpoint} is not available to the avatar.")
            return
        if endpoint == "chat/completions":
            body = clean_chat(body)
        self._proxy(method, "/v1/" + endpoint, body)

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
                self._json(502, {"error": {"message": "sc-core is not answering.", "type": "server_error",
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
        finally:
            conn.close()  # if the browser went away mid-reply, sc-core sees it and stops the turn


def patched_asset(server: Server, rel: str, path: Path) -> tuple[bytes, bytes] | None:
    """The file with its PATCHES applied (and gzipped), cached; None when none apply."""
    if rel not in PATCHES:
        return None
    if rel not in server.patched:
        text = path.read_text(encoding="utf-8")
        for old, new in PATCHES[rel]:
            n = text.count(old)
            if n != 1:
                log.warning("AIRI fix not applied to %s: its text occurs %d times", rel, n)
                continue
            text = text.replace(old, new)
        body = text.encode("utf-8")
        server.patched[rel] = (body, gzip.compress(body, 6))
    return server.patched[rel]


def make_server(cfg: Config, *, port: int | None = None, tls: ssl.SSLContext | None = None) -> Server:
    return Server(cfg, Handler, port=port, tls=tls)


def tls_context(cert: Path, key: Path) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(str(cert), str(key))
    return ctx


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stdout)
    env = os.environ
    dist = Path(env.get("SC_AVATAR_DIR", "/opt/sc/airi"))
    if not (dist / "index.html").is_file():
        log.error("no AIRI build at %s (index.html missing). See deploy/v3/README.md, section 13.", dist)
        sys.exit(CONFIG_ERROR)
    user = env.get("SC_AVATAR_USER", "jack")
    tokens = Path(env.get("SC_AVATAR_TOKENS", "/etc/sc/tokens"))
    try:
        token = load_token(tokens, user)
    except (OSError, LookupError) as exc:
        log.error("can't get %s's token: %s", user, exc)
        sys.exit(CONFIG_ERROR)
    core_host, _, core_port = env.get("SC_AVATAR_CORE", "127.0.0.1:8770").rpartition(":")
    stt_host, _, stt_port = env.get("SC_AVATAR_STT", "127.0.0.1:18081").rpartition(":")
    cfg = Config(dist=dist, token=token, host=env.get("SC_AVATAR_HOST", "0.0.0.0"),
                 port=int(env.get("SC_AVATAR_PORT", "8780")), core_host=core_host or "127.0.0.1",
                 core_port=int(core_port), user=user, voice=env.get("SC_AVATAR_VOICE", "alba"),
                 stt_host=stt_host or "127.0.0.1", stt_port=int(stt_port),
                 ca_cert=Path(env.get("SC_AVATAR_CA", "/etc/sc/tls/ca.crt")))
    servers = [make_server(cfg)]
    log.info("sc-avatar: http://%s:%d%s (sc-core %s:%d, talking as %s)", cfg.host, cfg.port, BASE,
             cfg.core_host, cfg.core_port, user)
    tls_port = env.get("SC_AVATAR_TLS_PORT", "").strip()
    if tls_port:
        cert = Path(env.get("SC_AVATAR_TLS_CERT", "/etc/sc/tls/server.crt"))
        key = Path(env.get("SC_AVATAR_TLS_KEY", "/etc/sc/tls/server.key"))
        try:
            servers.append(make_server(cfg, port=int(tls_port), tls=tls_context(cert, key)))
            log.info("sc-avatar: https://%s:%s%s (certificate %s)", cfg.host, tls_port, BASE, cert)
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
