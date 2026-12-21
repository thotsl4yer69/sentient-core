"""sc-avatar: the ATHENA page, its narrow proxy to sc-core, the model picker, apps and status."""

from __future__ import annotations

import gzip
import http.client
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import ClassVar

import pytest

from sc.avatar.server import (
    WEB,
    AppStatus,
    Config,
    chosen_avatar,
    clean_chat,
    gpu_load,
    list_avatars,
    list_moves,
    load_token,
    make_server,
    meminfo,
    orb_preset,
    temperature,
    vrm_licence,
    vrm_meta,
    vrm_thumbnail,
    vrm_title,
)

TOKEN = "t" * 40


class FakeCore(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    seen: ClassVar[list[tuple[str, str, str | None, bytes]]] = []

    def log_message(self, *args):
        pass

    def _reply(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-SC-Turn-Id", "turn-1")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        FakeCore.seen.append(("GET", self.path, self.headers.get("Authorization"), b""))
        if self.path == "/healthz":
            self._reply(200, b'{"status":"ok"}', "application/json")
        else:
            self._reply(200, json.dumps({"data": [{"id": "cortana"}]}).encode(), "application/json")

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        FakeCore.seen.append(("POST", self.path, self.headers.get("Authorization"), body))
        if self.path == "/v1/audio/speech":
            self._reply(200, b"RIFF....WAVE", "audio/wav")
        elif json.loads(body).get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("X-SC-Turn-Id", "turn-1")
            self.send_header("Connection", "close")
            self.end_headers()
            for piece in ("Hel", "lo"):
                self.wfile.write(b"data: " + json.dumps({"choices": [{"delta": {"content": piece}}]}).encode() + b"\n\n")
                self.wfile.flush()
            self.wfile.write(b"data: [DONE]\n\n")
            self.close_connection = True
        else:
            self._reply(200, json.dumps({"choices": [{"message": {"content": "Hello"}}]}).encode(), "application/json")


class FakePicker(BaseHTTPRequestHandler):
    """sc-model-picker's loopback API."""

    protocol_version = "HTTP/1.1"
    used: ClassVar[list[bytes]] = []

    def log_message(self, *args):
        pass

    def _reply(self, code, payload):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._reply(200, {"models": [{"id": "qwen3-8b", "label": "Qwen3 8B (default)"}],
                          "current": "qwen3-8b", "status": "Ready", "busy": False})

    def do_POST(self):
        FakePicker.used.append(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
        self._reply(202, {"models": [], "current": "qwen3-8b", "status": "Switching", "busy": True})


def _serve(server) -> threading.Thread:
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return t


@pytest.fixture
def web(tmp_path: Path) -> Path:
    web = tmp_path / "web"
    (web / "models").mkdir(parents=True)
    (web / "index.html").write_text(
        '<!doctype html><html><head><link rel="stylesheet" href="athena.css?v=__REV__"></head>'
        '<body><script type="module" src="athena.mjs?v=__REV__"></script></body></html>', encoding="utf-8")
    (web / "athena.mjs").write_text("console.log('athena')\n" * 100, encoding="utf-8")
    (web / "models" / "athena.glb").write_bytes(b"glTF" + b"\0" * 4000)
    (web / ".hidden").write_text("no", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("not for the LAN", encoding="utf-8")
    return web


@pytest.fixture
def avatar(web: Path, tmp_path: Path):
    FakeCore.seen = []
    FakePicker.used = []
    core = ThreadingHTTPServer(("127.0.0.1", 0), FakeCore)
    picker = ThreadingHTTPServer(("127.0.0.1", 0), FakePicker)
    _serve(core)
    _serve(picker)
    apps = AppStatus(check=lambda: {
        "gods_eye": {"up": True, "name": "Gods Eye", "detail": "HTTP 200 in 5 ms", "url": "http://x:5173/", "note": ""},
        "brain": {"up": True, "name": "Cortana brain", "detail": "active", "url": "", "note": ""},
        "_summary": {"up": 2, "total": 2, "down": [], "text": "2 of 2 up"}})
    cfg = Config(web=web, token=TOKEN, host="127.0.0.1", port=0, core_host="127.0.0.1",
                 core_port=core.server_address[1], picker_port=picker.server_address[1], user="jack",
                 state=tmp_path / "state")
    server = make_server(cfg, apps=apps)
    _serve(server)

    def request(method: str, path: str, body: bytes | None = None, headers: dict | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp, data

    yield request
    for s in (server, core, picker):
        s.shutdown()
        s.server_close()


def test_root_is_the_athena_page_with_a_revision(avatar):
    resp, data = avatar("GET", "/")
    html = data.decode()
    assert resp.status == 200 and resp.getheader("Cache-Control") == "no-cache"
    assert "__REV__" not in html and "athena.mjs?v=" in html
    assert TOKEN not in html


def test_the_old_airi_address_moves_to_athena(avatar):
    for path in ("/airi", "/airi/", "/airi/settings/modules"):
        resp, _ = avatar("GET", path)
        assert resp.status == 301 and resp.getheader("Location") == "/", path


def test_files_are_gzipped_and_revalidated_with_an_etag(avatar):
    resp, data = avatar("GET", "/athena.mjs", headers={"Accept-Encoding": "gzip, br"})
    assert resp.getheader("Content-Encoding") == "gzip"
    assert gzip.decompress(data).startswith(b"console.log")
    etag = resp.getheader("ETag")
    resp, data = avatar("GET", "/athena.mjs", headers={"If-None-Match": etag})
    assert resp.status == 304 and data == b""
    resp, data = avatar("GET", "/athena.mjs")
    assert resp.getheader("Content-Encoding") is None and data.startswith(b"console.log")
    resp, data = avatar("GET", "/models/athena.glb")
    assert resp.status == 200 and resp.getheader("Content-Type") == "model/gltf-binary"
    assert "max-age=86400" in resp.getheader("Cache-Control")


def test_moves_are_revalidated_so_reworked_moves_show(avatar, web):
    (web / "moves").mkdir()
    (web / "moves" / "jump.vrma").write_bytes(b"glTF" + b"\0" * 100)
    resp, _ = avatar("GET", "/moves/jump.vrma")
    assert resp.status == 200 and resp.getheader("Cache-Control") == "no-cache" and resp.getheader("ETag")


def test_nothing_outside_the_page_is_served(avatar):
    for path in ("/../secret.txt", "/%2e%2e/secret.txt", "/..%2fsecret.txt", "/.hidden", "/missing.js"):
        resp, data = avatar("GET", path)
        assert b"not for the LAN" not in data and resp.status == 404, path


def test_chat_is_streamed_through_with_the_token_added(avatar):
    body = json.dumps({"stream": True, "messages": [{"role": "system", "content": "be a pirate"},
                                                    {"role": "user", "content": "hi"}]}).encode()
    resp, data = avatar("POST", "/api/chat", body=body,
                        headers={"Content-Type": "application/json", "Authorization": "Bearer page-sent-this"})
    assert resp.status == 200 and resp.getheader("Content-Type") == "text/event-stream"
    assert data.count(b"data: ") == 3 and data.endswith(b"data: [DONE]\n\n")
    method, path, auth, sent = FakeCore.seen[-1]
    assert (method, path, auth) == ("POST", "/v1/chat/completions", "Bearer " + TOKEN)
    assert json.loads(sent)["messages"] == [{"role": "user", "content": "hi"}]  # no system prompt from browsers


def test_speech_passes_through(avatar):
    resp, data = avatar("POST", "/api/speech", body=b'{"input":"hello"}', headers={"Content-Type": "application/json"})
    assert resp.status == 200 and resp.getheader("Content-Type") == "audio/wav" and data == b"RIFF....WAVE"
    assert FakeCore.seen[-1][:3] == ("POST", "/v1/audio/speech", "Bearer " + TOKEN)


def test_models_go_to_the_picker(avatar):
    resp, data = avatar("GET", "/api/models")
    assert resp.status == 200 and json.loads(data)["current"] == "qwen3-8b"
    resp, data = avatar("POST", "/api/models", body=b'{"id":"gemma4-e2b"}', headers={"Content-Type": "application/json"})
    assert resp.status == 202 and json.loads(data)["busy"] is True
    assert json.loads(FakePicker.used[-1]) == {"id": "gemma4-e2b"}


def test_apps_and_status(avatar):
    resp, data = avatar("GET", "/api/apps")
    j = json.loads(data)
    assert resp.status == 200 and j["summary"] == "2 of 2 up"
    assert [a["id"] for a in j["apps"]] == ["gods_eye", "brain"]
    resp, data = avatar("GET", "/api/status")
    j = json.loads(data)
    assert j["core"] is True and j["keep_url"].endswith("/keep-home/orin")


def test_other_paths_are_not_reachable(avatar):
    before = len(FakeCore.seen)
    for method, path in (("POST", "/api/background"), ("GET", "/api/chat"), ("POST", "/v1/chat/completions"),
                         ("GET", "/api/turns")):
        resp, _ = avatar(method, path, body=b"{}" if method == "POST" else None)
        assert resp.status in (404, 405), path
    assert len(FakeCore.seen) == before


def test_oversized_bodies_are_refused(avatar):
    before = len(FakeCore.seen)
    resp, _ = avatar("POST", "/api/chat", headers={"Content-Length": str((1 << 20) + 1)})
    assert resp.status == 413 and len(FakeCore.seen) == before


def test_core_and_picker_down_are_502s(web):
    cfg = Config(web=web, token=TOKEN, host="127.0.0.1", port=0, core_port=1, picker_port=1)
    server = make_server(cfg, apps=AppStatus(check=lambda: {"_summary": {}}))
    _serve(server)
    conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
    conn.request("POST", "/api/speech", body=b'{"input":"x"}')
    resp = conn.getresponse()
    assert resp.status == 502 and json.loads(resp.read())["error"]["code"] == "core_unreachable"
    conn.request("GET", "/api/models")
    resp = conn.getresponse()
    assert resp.status == 502 and json.loads(resp.read())["error"]["code"] == "picker_unreachable"
    conn.request("GET", "/api/status")
    resp = conn.getresponse()
    assert resp.status == 200 and json.loads(resp.read())["core"] is False
    conn.close()
    server.shutdown()
    server.server_close()


def test_load_token_picks_the_users_chat_line(tmp_path):
    f = tmp_path / "tokens"
    f.write_text("# user scopes token\nvoice chat+speaker " + "v" * 40 + "\njack chat " + "j" * 40 + "\n")
    assert load_token(f, "jack") == "j" * 40
    with pytest.raises(LookupError):
        load_token(f, "partner")


def test_clean_chat_keeps_only_the_words():
    raw = json.dumps({"model": "cortana", "stream": True, "messages": [
        {"role": "system", "content": "Your name is AIRI..."},
        {"role": "user", "content": "What time is it?"},
        {"role": "assistant", "content": '<|ACT {"emotion": "happy"}|> It is ten to seven. <|DELAY:1|>'},
        {"role": "user", "content": [{"type": "text", "text": "Thanks"}]},
        {"role": "tool", "content": "x"},
    ]}).encode()
    body = json.loads(clean_chat(raw))
    assert body["stream"] is True and body["model"] == "cortana"
    assert body["sc_history"] == "client"   # New chat on the page really starts fresh
    assert body["messages"] == [
        {"role": "user", "content": "What time is it?"},
        {"role": "assistant", "content": "It is ten to seven."},
        {"role": "user", "content": "Thanks"},
    ]
    assert clean_chat(b"not json") == b"not json"


def test_meminfo_and_temperature(tmp_path):
    mi = tmp_path / "meminfo"
    mi.write_text("MemTotal:        7802048 kB\nMemFree:  100 kB\nMemAvailable:    2381824 kB\nHugePages_Total: 0\n")
    used, total = meminfo(mi)
    assert round(total, 2) == 7.44 and round(used, 2) == 5.17
    assert meminfo(tmp_path / "missing") is None
    for i, t in enumerate(("48500", "52250", "-40000", "oops")):
        (tmp_path / f"thermal_zone{i}").mkdir()
        (tmp_path / f"thermal_zone{i}" / "temp").write_text(t)
    assert temperature(tmp_path) == 52.25


def test_the_shipped_page_is_complete():
    """The real sc/avatar/web: every file the page imports is there (no CDN: the page works offline)."""
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert "__REV__" in html and "athena.mjs" in html
    for rel in ("athena.mjs", "athena.css", "avatar.mjs", "avatars.mjs", "lipsync.mjs", "models/athena.glb",
                "models/lillith.vrm", "models/vita.vrm", "orb.mjs", "orb-stage.mjs", "models/fairy-sprite.orb",
                "vendor/three-vrm.module.min.js", "vendor/three-vrm-animation.module.min.js",
                "moves/idle.vrma", "moves/talk.vrma", "moves/moves.json",
                "vendor/three/three.module.min.js", "vendor/three/addons/loaders/GLTFLoader.js",
                "vendor/three/addons/utils/BufferGeometryUtils.js",
                "vendor/three/addons/environments/RoomEnvironment.js",
                "vendor/three/addons/libs/meshopt_decoder.module.js"):
        assert (WEB / rel).is_file(), rel
    assert (WEB / "models" / "athena.glb").read_bytes()[:4] == b"glTF"
    import re

    for js in [*WEB.glob("*.mjs"), WEB / "index.html"]:
        text = js.read_text(encoding="utf-8")
        assert not re.search(r"""(from\s+|import\(\s*|src=|href=)['"]https?://(?!192\.168\.)""", text), js.name


class FakeWhisper(BaseHTTPRequestHandler):
    """whisper-server's /inference: checks it got 16 kHz mono WAV in the 'file' field."""

    protocol_version = "HTTP/1.1"
    got: ClassVar[list[bytes]] = []

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        FakeWhisper.got.append(body)
        ok = self.path == "/inference" and b'name="file"' in body and b"RIFF" in body and b"WAVEfmt" in body
        reply = json.dumps({"text": " Turn on movie mode. " if ok else "bad request"}).encode()
        self.send_response(200 if ok else 400)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)


def _wav(seconds: float = 0.5, rate: int = 44100) -> bytes:
    import io
    import math
    import struct
    import wave

    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(rate)
        frames = b"".join(struct.pack("<hh", int(8000 * math.sin(i / 20)), 0) for i in range(int(rate * seconds)))
        w.writeframes(frames)
    return buf.getvalue()


def _multipart(audio: bytes) -> tuple[bytes, str]:
    b = "xyzBOUNDARY"
    body = (f"--{b}\r\nContent-Disposition: form-data; name=\"model\"\r\n\r\nwhisper\r\n"
            f"--{b}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.wav\"\r\n"
            f"Content-Type: audio/wav\r\n\r\n").encode() + audio + f"\r\n--{b}--\r\n".encode()
    return body, f"multipart/form-data; boundary={b}"


def test_microphone_audio_is_converted_and_transcribed(web):
    import shutil as sh

    if not sh.which("ffmpeg"):
        pytest.skip("ffmpeg not installed")
    whisper = ThreadingHTTPServer(("127.0.0.1", 0), FakeWhisper)
    _serve(whisper)
    cfg = Config(web=web, token=TOKEN, host="127.0.0.1", port=0, stt_host="127.0.0.1",
                 stt_port=whisper.server_address[1])
    server = make_server(cfg)
    _serve(server)
    body, ctype = _multipart(_wav())
    conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=30)
    conn.request("POST", "/api/transcribe", body=body, headers={"Content-Type": ctype})
    resp = conn.getresponse()
    data = json.loads(resp.read())
    assert resp.status == 200 and data == {"text": "Turn on movie mode."}
    assert b"\x80>\x00\x00" in FakeWhisper.got[-1]  # 16000 Hz in the WAV header ffmpeg wrote
    conn.request("POST", "/api/transcribe", body=b"not audio", headers={"Content-Type": "audio/webm"})
    resp = conn.getresponse()
    resp.read()
    assert resp.status == 400
    conn.close()
    server.shutdown()
    whisper.shutdown()


def test_https_listener_serves_the_page_and_the_ca(web, tmp_path):
    import shutil as sh
    import ssl
    import subprocess

    from sc.avatar.server import tls_context

    if not sh.which("openssl"):
        pytest.skip("openssl not installed")
    key, crt = tmp_path / "server.key", tmp_path / "server.crt"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                    "-nodes", "-days", "1", "-keyout", str(key), "-out", str(crt), "-subj", "/CN=127.0.0.1",
                    "-addext", "subjectAltName=IP:127.0.0.1"], check=True, capture_output=True)
    cfg = Config(web=web, token=TOKEN, host="127.0.0.1", port=0, ca_cert=crt)
    plain = make_server(cfg)
    secure = make_server(cfg, port=0, tls=tls_context(crt, key))
    _serve(plain)
    _serve(secure)
    ctx = ssl.create_default_context(cafile=str(crt))
    conn = http.client.HTTPSConnection("127.0.0.1", secure.server_address[1], context=ctx, timeout=10)
    conn.request("GET", "/")
    resp = conn.getresponse()
    assert resp.status == 200 and b"athena.mjs" in resp.read()
    conn.close()
    # A client that doesn't trust the certificate is dropped without hurting the server.
    bad = http.client.HTTPSConnection("127.0.0.1", secure.server_address[1], timeout=10,
                                      context=ssl.create_default_context())
    with pytest.raises(ssl.SSLError):
        bad.request("GET", "/")
    # Plain HTTP still works, and offers the CA certificate for phones (old address too).
    for path in ("/ca.crt", "/airi/ca.crt"):
        conn = http.client.HTTPConnection("127.0.0.1", plain.server_address[1], timeout=10)
        conn.request("GET", path)
        resp = conn.getresponse()
        assert resp.status == 200 and resp.read() == crt.read_bytes(), path
        assert resp.getheader("Content-Type") == "application/x-x509-ca-cert"
        conn.close()
    for s in (plain, secure):
        s.shutdown()
        s.server_close()


def test_the_shipped_avatars_and_moves():
    """Lillith (VRM, the default), Vita (VRM) and Athena (GLB, the fallback); the moves Jack asked for."""
    avatars = {a["url"]: a for a in list_avatars(WEB)}
    assert avatars["models/lillith.vrm"]["name"] == "Lillith - Alt Bane" and avatars["models/lillith.vrm"]["kind"] == "vrm"
    assert avatars["models/athena.glb"]["kind"] == "glb" and avatars["models/vita.vrm"]["mb"] < 10
    assert avatars["models/lillith.vrm"]["mb"] < 20
    moves = {m["name"]: m for m in list_moves(WEB)}
    for name in ("idle", "jump", "raise-arms", "kneel", "sit", "wave", "dance", "turn-around"):
        assert name in moves, name
        head = (WEB / "moves" / f"{name}.vrma").read_bytes()
        assert head[:4] == b"glTF" and b"VRMC_vrm_animation" in head[:4096], name
    assert moves["idle"]["hidden"] and not moves["jump"]["hidden"]
    assert "turn around" in moves["turn-around"]["words"]


def test_the_shipped_fairy_orbs():
    """Five fairy-orb presets, each naming a design and colour that orb.mjs draws."""
    import re

    js = (WEB / "orb.mjs").read_text(encoding="utf-8")
    orbs = [a for a in list_avatars(WEB) if a["kind"] == "orb"]
    assert len(orbs) == 5
    for a in orbs:
        assert a["url"].startswith("models/fairy-") and a["url"].endswith(".orb") and not a["thumb"]
        assert re.search(rf"\n  {a['orb']['design']}: {{", js), a["url"]
        assert re.search(rf"\n  {a['orb']['color']}: +{{", js), a["url"]
        assert f"glow: '{a['orb']['glow']}'" in js, a["url"]


def test_orb_presets_are_checked(avatar, web, tmp_path):
    models = web / "models"
    (models / "fairy-a.orb").write_text('{"name": "Fairy A", "design": "sprite", "color": "moonlight", "glow": "#6fcbff"}',
                                        encoding="utf-8")
    (models / "fairy-b.orb").write_text('{"design": "moth", "color": "ember", "glow": "red"}', encoding="utf-8")
    (models / "broken.orb").write_text("{not json", encoding="utf-8")
    (models / "nodesign.orb").write_text('{"name": "x", "color": "ember"}', encoding="utf-8")
    (models / "huge.orb").write_text('{"design": "sprite", "color": "rose", "pad": "' + "x" * 5000 + '"}', encoding="utf-8")
    assert orb_preset(models / "fairy-b.orb") == {"name": "Fairy B", "design": "moth", "color": "ember", "glow": "#6fcbff"}
    j = json.loads(avatar("GET", "/api/avatars")[1])
    orbs = {a["url"]: a for a in j["avatars"] if a["kind"] == "orb"}
    assert sorted(orbs) == ["models/fairy-a.orb", "models/fairy-b.orb"]
    assert orbs["models/fairy-a.orb"]["name"] == "Fairy A" and orbs["models/fairy-a.orb"]["orb"]["design"] == "sprite"
    resp, data = avatar("POST", "/api/avatar", json.dumps({"url": "models/fairy-a.orb"}).encode())
    assert resp.status == 200 and json.loads(avatar("GET", "/api/avatars")[1])["default"] == "models/fairy-a.orb"
    resp, data = avatar("GET", "/models/fairy-a.orb")
    assert resp.status == 200 and resp.getheader("Content-Type") == "application/json" and b"sprite" in data
    assert avatar("POST", "/api/avatar", json.dumps({"url": "models/broken.orb"}).encode())[0].status == 400
    assert avatar("GET", "/api/avatar-thumb?url=models/fairy-a.orb")[0].status == 404
    # a preset dropped in the folder for avatars added from the screen is never offered
    added = tmp_path / "state" / "avatars"
    added.mkdir(parents=True, exist_ok=True)
    (added / "sneaky.orb").write_text('{"design": "sprite", "color": "rose"}', encoding="utf-8")
    urls = [a["url"] for a in json.loads(avatar("GET", "/api/avatars")[1])["avatars"]]
    assert "user-avatars/sneaky.orb" not in urls
    assert avatar("POST", "/api/avatar", json.dumps({"url": "user-avatars/sneaky.orb"}).encode())[0].status == 400


def test_avatars_and_moves_are_read_from_their_folders(web):
    (web / "moves").mkdir()
    (web / "moves" / "back-flip.vrma").write_bytes(b"glTF")
    (web / "moves" / "moves.json").write_text('{"back-flip": ["backflip", "flip"]}', encoding="utf-8")
    (web / "moves" / "_draft.vrma").write_bytes(b"glTF")
    (web / "models" / "other.vrm").write_bytes(b"not a glTF")
    assert list_moves(web) == [{"name": "back-flip", "words": ["backflip", "flip"], "hidden": False}]
    names = [a["url"] for a in list_avatars(web)]
    assert names == ["models/athena.glb", "models/other.vrm"]
    assert vrm_title(web / "models" / "other.vrm") == ("", "")


# ── swappable avatars ─────────────────────────────────────────────────────
PNG = b"\x89PNG\r\n\x1a\n" + b"thumb" * 20
BONES = ["hips", "spine", "head", "leftUpperArm", "rightUpperArm"]


def make_vrm(*, version: str = "0", everyone: bool = True, bones: list[str] = BONES, title: str = "Test Avatar",
             pad: int = 0) -> bytes:
    """A small VRM: metadata, a humanoid, and a thumbnail image in the binary chunk."""
    blob = PNG + b"\0" * ((4 - len(PNG) % 4) % 4) + b"\0" * pad
    gltf = {"asset": {"version": "2.0"}, "buffers": [{"byteLength": len(blob)}],
            "bufferViews": [{"buffer": 0, "byteOffset": 0, "byteLength": len(PNG)}],
            "images": [{"bufferView": 0, "mimeType": "image/png"}], "textures": [{"source": 0}]}
    if version == "0":
        gltf["extensions"] = {"VRM": {"meta": {
            "title": title, "author": "Someone", "texture": 0,
            "allowedUserName": "Everyone" if everyone else "OnlyAuthor", "licenseName": "Other",
            "otherPermissionUrl": "https://hub.vroid.com/license?allowed_to_use_user=everyone&modification=allow"},
            "humanoid": {"humanBones": [{"bone": b, "node": i} for i, b in enumerate(bones)]}}}
    else:
        gltf["extensions"] = {"VRMC_vrm": {"specVersion": "1.0", "meta": {
            "name": title, "authors": ["A", "B"], "thumbnailImage": 0,
            "avatarPermission": "everyone" if everyone else "onlyAuthor", "modification": "prohibited",
            "creditNotation": "required"},
            "humanoid": {"humanBones": {b: {"node": i} for i, b in enumerate(bones)}}}}
    js = json.dumps(gltf).encode()
    js += b" " * ((4 - len(js) % 4) % 4)
    total = 12 + 8 + len(js) + 8 + len(blob)
    return (b"glTF" + (2).to_bytes(4, "little") + total.to_bytes(4, "little")
            + len(js).to_bytes(4, "little") + b"JSON" + js
            + len(blob).to_bytes(4, "little") + b"BIN\0" + blob)


def test_vrm_metadata_licence_and_thumbnail(tmp_path):
    v0, v1 = tmp_path / "a.vrm", tmp_path / "b.vrm"
    v0.write_bytes(make_vrm())
    v1.write_bytes(make_vrm(version="1", title="Second"))
    assert vrm_title(v0) == ("Test Avatar", "Someone") and vrm_title(v1) == ("Second", "A, B")
    assert vrm_thumbnail(v0) == (PNG, "image/png") and vrm_thumbnail(v1) == (PNG, "image/png")
    from sc.avatar.server import gltf_json

    lic0 = vrm_licence(*vrm_meta(gltf_json(v0)[0]))
    assert lic0["use"] and lic0["modify"] and lic0["text"].startswith("VRoid Hub licence")
    lic1 = vrm_licence(*vrm_meta(gltf_json(v1)[0]))
    assert lic1["use"] and not lic1["modify"] and lic1["credit"]
    shipped = {a["url"]: a for a in list_avatars(WEB)}
    assert shipped["models/vita.vrm"]["name"] == "Vita" and "anyone may use it" in shipped["models/vita.vrm"]["licence"]


def test_big_files_are_streamed_from_disk_not_cached(avatar, web):
    big = web / "models" / "big.vrm"
    big.write_bytes(make_vrm(pad=3 << 20))
    resp, data = avatar("GET", "/models/big.vrm", headers={"Accept-Encoding": "gzip"})
    assert resp.status == 200 and data == big.read_bytes()
    assert resp.getheader("Content-Encoding") is None and resp.getheader("Cache-Control") == "public, max-age=86400"
    etag = resp.getheader("ETag")
    resp, data = avatar("GET", "/models/big.vrm", headers={"If-None-Match": etag})
    assert resp.status == 304 and data == b""
    resp, data = avatar("HEAD", "/models/big.vrm")
    assert resp.status == 200 and data == b"" and resp.getheader("Content-Length") == str(big.stat().st_size)
    resp, _ = avatar("GET", "/models/athena.glb")  # small files are still cached (and gzipped)
    assert resp.status == 200


def test_the_chosen_avatar_is_remembered_for_every_screen(avatar, web, tmp_path):
    (web / "models" / "lillith.vrm").write_bytes(make_vrm(title="Lillith"))
    (web / "models" / "vita.vrm").write_bytes(make_vrm(title="Vita"))
    resp, data = avatar("GET", "/api/avatars")
    j = json.loads(data)
    assert j["default"] == "models/lillith.vrm" and j["can_add"] is True
    vita = next(a for a in j["avatars"] if a["url"] == "models/vita.vrm")
    assert vita["thumb"] and not vita["added"] and vita["name"] == "Vita"
    resp, data = avatar("POST", "/api/avatar", json.dumps({"url": "models/vita.vrm"}).encode())
    assert resp.status == 200 and json.loads(data)["saved"] is True
    assert json.loads(avatar("GET", "/api/avatars")[1])["default"] == "models/vita.vrm"
    for bad in ("models/nope.vrm", "../secret.txt", "models/../../secret.txt", "index.html"):
        resp, _ = avatar("POST", "/api/avatar", json.dumps({"url": bad}).encode())
        assert resp.status == 400, bad
    (web / "models" / "vita.vrm").unlink()  # a chosen avatar that went away: back to the default
    assert chosen_avatar(web, tmp_path / "state") == "models/lillith.vrm"
    resp, data = avatar("GET", "/api/avatar-thumb?url=models/lillith.vrm")
    assert resp.status == 200 and data == PNG and resp.getheader("Content-Type") == "image/png"
    assert avatar("GET", "/api/avatar-thumb?url=models/athena.glb")[0].status == 404


def test_an_avatar_added_from_the_screen(avatar, web, tmp_path):
    resp, data = avatar("POST", "/api/avatars/upload?name=My%20Fancy%20Girl%21.vrm", make_vrm(version="1", title="Fancy"),
                        {"Content-Type": "application/octet-stream"})
    assert resp.status == 200, data
    added = json.loads(data)["avatar"]
    assert added["url"] == "user-avatars/my-fancy-girl.vrm" and added["added"] and added["name"] == "Fancy"
    stored = tmp_path / "state" / "avatars" / "my-fancy-girl.vrm"
    assert stored.is_file() and not list(stored.parent.glob(".upload-*"))
    resp, data = avatar("GET", "/user-avatars/my-fancy-girl.vrm")
    assert resp.status == 200 and data == stored.read_bytes()
    urls = [a["url"] for a in json.loads(avatar("GET", "/api/avatars")[1])["avatars"]]
    assert "user-avatars/my-fancy-girl.vrm" in urls
    # the same name again gets its own file
    resp, data = avatar("POST", "/api/avatars/upload?name=my-fancy-girl.vrm", make_vrm())
    assert json.loads(data)["avatar"]["url"] == "user-avatars/my-fancy-girl-2.vrm"
    # chosen, then removed: the choice goes back to the default
    avatar("POST", "/api/avatar", json.dumps({"url": "user-avatars/my-fancy-girl.vrm"}).encode())
    resp, data = avatar("POST", "/api/avatars/remove", json.dumps({"url": "user-avatars/my-fancy-girl.vrm"}).encode())
    assert resp.status == 200 and json.loads(data)["default"] == "models/lillith.vrm" and not stored.exists()
    # shipped avatars can't be removed, and nothing outside the folder is served
    resp, _ = avatar("POST", "/api/avatars/remove", json.dumps({"url": "models/athena.glb"}).encode())
    assert resp.status == 403 and (web / "models" / "athena.glb").exists()
    for path in ("/user-avatars/../avatars/my-fancy-girl-2.vrm", "/user-avatars/.upload-x.part", "/user-avatars/"):
        assert avatar("GET", path)[0].status == 404, path


def test_added_avatars_are_checked(avatar, tmp_path):
    cases = [
        (b"not a vrm at all" * 10, "isn't a VRM"),
        (make_vrm(everyone=False), "licence"),
        (make_vrm(version="1", everyone=False), "licence"),
        (make_vrm(bones=["hips"]), "humanoid"),
    ]
    for body, why in cases:
        resp, data = avatar("POST", "/api/avatars/upload?name=x.vrm", body)
        assert resp.status == 400 and why in json.loads(data)["error"]["message"], why
    gltf = make_vrm().replace(b'"VRM"', b'"XYZ"')
    resp, data = avatar("POST", "/api/avatars/upload?name=x.vrm", gltf)
    assert resp.status == 400 and "not a VRM" in json.loads(data)["error"]["message"]
    assert not list((tmp_path / "state" / "avatars").glob("*"))
    resp, _ = avatar("POST", "/api/avatars/upload?name=x.vrm", b"", {"Content-Length": "0"})
    assert resp.status == 413
    resp, _ = avatar("POST", "/api/avatars/upload?name=x.vrm", b"x", {"Content-Length": str(200 << 20)})
    assert resp.status == 413


def test_without_a_state_folder_avatars_still_switch(web):
    cfg = Config(web=web, token=TOKEN, host="127.0.0.1", port=0, user="jack")
    server = make_server(cfg)
    _serve(server)
    try:
        conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
        conn.request("GET", "/api/avatars")
        j = json.loads(conn.getresponse().read())
        assert j["can_add"] is False and j["default"] == "models/lillith.vrm"
        conn.request("POST", "/api/avatar", body=json.dumps({"url": "models/athena.glb"}))
        assert json.loads(conn.getresponse().read()) == {"avatar": "models/athena.glb", "saved": False}
        conn.request("POST", "/api/avatars/upload?name=a.vrm", body=make_vrm())
        assert conn.getresponse().status == 503
        conn.close()
    finally:
        server.shutdown()
        server.server_close()


def test_gpu_load_reads_the_tegra_sysfs_value(tmp_path):
    assert gpu_load(tmp_path) is None  # not a Jetson
    f = tmp_path / "devices" / "platform" / "17000000.gpu" / "load"
    f.parent.mkdir(parents=True)
    f.write_text("436\n")
    assert gpu_load(tmp_path) == 43.6


def test_page_stays_and_where_names_the_one_address(web, tmp_path):
    # 21 Dec 2026: a server redirect sent the ATHENA PC (no Tailscale) to an address it couldn't open.
    # Now every page load answers where it is, and /where.json lets the page move only when it can.
    cfg = Config(web=web, token=TOKEN, host="127.0.0.1", port=0, canonical="https://nano.tail1.ts.net:8781/")
    server = make_server(cfg, apps=AppStatus(check=lambda: {"_summary": {"text": ""}}))
    _serve(server)
    port = server.server_address[1]

    def get(path, host=f"192.168.1.160:{port}"):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request("GET", path, headers={"Host": host})
        resp = conn.getresponse()
        body = resp.read()
        conn.close()
        return resp, body

    try:
        assert get("/")[0].status == 200
        assert get("/index.html")[0].status == 200
        assert get("/?here")[0].status == 200
        r, body = get("/where.json")
        assert r.status == 200 and json.loads(body) == {"url": "https://nano.tail1.ts.net:8781/"}
        assert get("/athena.mjs")[0].status == 200 and get("/healthz")[0].status == 200
    finally:
        server.shutdown()
        server.server_close()
    cfg = Config(web=web, token=TOKEN, host="127.0.0.1", port=0)
    server = make_server(cfg, apps=AppStatus(check=lambda: {"_summary": {"text": ""}}))
    _serve(server)
    port = server.server_address[1]
    try:
        assert json.loads(get("/where.json")[1]) == {"url": ""}
    finally:
        server.shutdown()
        server.server_close()
