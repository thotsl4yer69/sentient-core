"""sc-avatar: static AIRI build, shim injection, and the narrow proxy to sc-core."""

from __future__ import annotations

import gzip
import http.client
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import ClassVar

import pytest

from sc.avatar.server import PATCH_REV, Config, clean_chat, load_token, make_server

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


def _serve(server) -> threading.Thread:
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return t


@pytest.fixture
def avatar(tmp_path: Path):
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text(
        "<!doctype html><html><head>\n<!-- Orin candidate needs HTTPS for Web Locks and microphone permissions. -->\n"
        "<script>if (!window.isSecureContext) location.replace('/chat' + location.hash);</script>\n"
        "<title>AIRI</title></head><body></body></html>", encoding="utf-8")
    (dist / "assets" / "app-abc123.js").write_text("console.log('app')\n" * 50, encoding="utf-8")
    (dist / "assets" / "app-abc123.js.gz").write_bytes(gzip.compress((dist / "assets" / "app-abc123.js").read_bytes()))
    (dist / "assets" / "model.vrm").write_bytes(b"glTF" + b"\0" * 100)
    (dist / "assets" / "auxiliary-DNBG2ed9.js").write_text(
        "x;\nif (speechOnly.trim()) {\nbuildingMessage.content += speechOnly;\n}\n"
        '"message": { "character-name": {\n\t\t\t\t\t"airi": "AIRI",\n\t\t\t\t\t"you": "You"\n} }\n',
        encoding="utf-8")
    # As in the build: the signed-out header button and the phone drawer's account row.
    (dist / "assets" / "pages-CuW_ZXIP.js").write_text(
        'createBaseVNode("button", {\n\t\t\t\t"p-2": "",\n\t\t\t\ttitle: "Sign in",\n\t\t\t\ttype: "button",\n'
        "\t\t\t\tonClick: _cache[0] || (_cache[0] = ($event) => unref(authStore).needsLogin = true)\n"
        "\t\t\t}, []);\ncreateVNode(unref(ghost_button_default), {\n\t\t\t\t\t\t\tblock: \"\",\n\t\t\t\t\t\t\t"
        'onClick: _cache[0] || (_cache[0] = ($event) => openPanel("account"))\n\t\t\t\t\t\t}, {});\n',
        encoding="utf-8")
    (dist / "assets" / "auxiliary-DNBG2ed9.js.gz").write_bytes(gzip.compress(b"stale unpatched copy"))
    (tmp_path / "secret.txt").write_text("not for the LAN", encoding="utf-8")

    FakeCore.seen = []
    core = ThreadingHTTPServer(("127.0.0.1", 0), FakeCore)
    _serve(core)
    cfg = Config(dist=dist, token=TOKEN, host="127.0.0.1", port=0, core_host="127.0.0.1",
                 core_port=core.server_address[1], user="jack", voice="alba")
    server = make_server(cfg)
    _serve(server)

    def request(method: str, path: str, body: bytes | None = None, headers: dict | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp, data

    yield request
    server.shutdown()
    core.shutdown()
    server.server_close()
    core.server_close()


def test_root_redirects_to_the_app(avatar):
    resp, _ = avatar("GET", "/")
    assert resp.status == 302 and resp.getheader("Location") == "/airi/"


def test_index_gets_the_shim_and_loses_the_insecure_redirect(avatar):
    resp, data = avatar("GET", "/airi/")
    html = data.decode()
    assert resp.status == 200 and resp.getheader("Cache-Control") == "no-cache"
    assert "isSecureContext" not in html and "Orin candidate" not in html
    assert '<script src="/airi/sc-shim.js"></script>' in html
    assert html.index("sc-shim.js") < html.index("<title>")  # before AIRI's own scripts
    conf = json.loads(html.split("window.__SC_AVATAR__=", 1)[1].split("</script>", 1)[0])
    assert conf == {"model": "cortana", "voice": "alba", "user": "jack", "patchRev": PATCH_REV,
                    "patched": ["/airi/assets/auxiliary-DNBG2ed9.js", "/airi/assets/pages-CuW_ZXIP.js"]}
    assert TOKEN not in html


def test_shim_is_served(avatar):
    resp, data = avatar("GET", "/airi/sc-shim.js")
    assert resp.status == 200 and resp.getheader("Content-Type").startswith("text/javascript")
    assert b"audioWorklet" in data and TOKEN.encode() not in data


def test_assets_are_gzipped_when_accepted_and_cached(avatar):
    resp, data = avatar("GET", "/airi/assets/app-abc123.js", headers={"Accept-Encoding": "gzip, br"})
    assert resp.getheader("Content-Encoding") == "gzip"
    assert gzip.decompress(data).startswith(b"console.log")
    assert "immutable" in resp.getheader("Cache-Control")
    resp, data = avatar("GET", "/airi/assets/app-abc123.js")
    assert resp.getheader("Content-Encoding") is None and data.startswith(b"console.log")
    resp, data = avatar("GET", "/airi/assets/model.vrm")
    assert resp.status == 200 and resp.getheader("Content-Type") == "application/octet-stream" and data.startswith(b"glTF")


def test_client_routes_get_the_app_and_missing_files_404(avatar):
    resp, data = avatar("GET", "/airi/settings/modules")
    assert resp.status == 200 and b"sc-shim.js" in data
    resp, _ = avatar("GET", "/airi/assets/missing.js")
    assert resp.status == 404


def test_nothing_outside_the_build_is_served(avatar):
    for path in ("/airi/../secret.txt", "/airi/%2e%2e/secret.txt", "/airi/..%2fsecret.txt", "/secret.txt"):
        resp, data = avatar("GET", path)
        assert b"not for the LAN" not in data, path
        assert resp.status in (200, 404)


def test_chat_is_streamed_through_with_the_token_added(avatar):
    body = json.dumps({"stream": True, "messages": [{"role": "user", "content": "hi"}]}).encode()
    resp, data = avatar("POST", "/airi/v1/chat/completions", body=body,
                        headers={"Content-Type": "application/json", "Authorization": "Bearer page-sent-this"})
    assert resp.status == 200 and resp.getheader("Content-Type") == "text/event-stream"
    assert resp.getheader("X-SC-Turn-Id") == "turn-1"
    assert data.count(b"data: ") == 3 and data.endswith(b"data: [DONE]\n\n")
    method, path, auth, sent = FakeCore.seen[-1]
    assert (method, path, auth) == ("POST", "/v1/chat/completions", "Bearer " + TOKEN)
    assert json.loads(sent)["messages"][0]["content"] == "hi"


def test_speech_and_models_pass_through(avatar):
    resp, data = avatar("POST", "/airi/v1/audio/speech", body=b'{"input":"hello"}',
                        headers={"Content-Type": "application/json"})
    assert resp.status == 200 and resp.getheader("Content-Type") == "audio/wav" and data == b"RIFF....WAVE"
    resp, data = avatar("GET", "/airi/v1/models")
    assert json.loads(data)["data"][0]["id"] == "cortana"
    resp, data = avatar("GET", "/airi/v1/audio/voices")
    assert json.loads(data)["voices"][0]["id"] == "alba"


def test_other_core_endpoints_are_not_reachable(avatar):
    before = len(FakeCore.seen)
    for method, path in (("POST", "/airi/v1/background/completions"), ("POST", "/airi/v1/turns/x/cancel"),
                         ("GET", "/airi/v1/healthz")):
        resp, _ = avatar(method, path, body=b"{}" if method == "POST" else None)
        assert resp.status == 404, path
    # Transcription is answered here (ffmpeg + sc-stt), never by sc-core.
    resp, _ = avatar("POST", "/airi/v1/audio/transcriptions", body=b"{}")
    assert resp.status in (400, 500)
    assert len(FakeCore.seen) == before


def test_oversized_bodies_are_refused(avatar):
    before = len(FakeCore.seen)
    port = avatar("GET", "/healthz")[0]  # (any request: the fixture's server is up)
    assert port.status == 200
    # Refused on the declared length, before any of the body is read.
    resp, _ = avatar("POST", "/airi/v1/chat/completions", headers={"Content-Length": str((1 << 20) + 1)})
    assert resp.status == 413 and len(FakeCore.seen) == before


def test_core_down_is_a_502(avatar, tmp_path):
    cfg = Config(dist=tmp_path / "dist", token=TOKEN, host="127.0.0.1", port=0, core_host="127.0.0.1", core_port=1)
    server = make_server(cfg)
    _serve(server)
    conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
    conn.request("POST", "/airi/v1/audio/speech", body=b'{"input":"x"}')
    resp = conn.getresponse()
    assert resp.status == 502 and json.loads(resp.read())["error"]["code"] == "core_unreachable"
    conn.close()
    server.shutdown()
    server.server_close()


def test_load_token_picks_the_users_chat_line(tmp_path):
    f = tmp_path / "tokens"
    f.write_text("# user scopes token\nvoice chat+speaker " + "v" * 40 + "\njack chat " + "j" * 40 + "\n")
    assert load_token(f, "jack") == "j" * 40
    with pytest.raises(LookupError):
        load_token(f, "partner")


AIRI_TURN = ("[2026-12-13 18:58] Hello! Please introduce yourself?\n[Context]\n"
             "- system:airi-runtime-prompt: Streaming control tokens use the exact `<|NAME payload|>` form.\n"
             "- minecraft: no bot")


def test_airi_wrapping_is_removed_before_sc_core():
    raw = json.dumps({"model": "cortana", "stream": True, "messages": [
        {"role": "system", "content": "Your name is AIRI..."},
        {"role": "user", "content": "[2026-12-13 18:50] What time is it?"},
        {"role": "assistant", "content": '<|ACT {"emotion": "happy"}|> It is ten to seven. <|DELAY:1|>'},
        {"role": "user", "content": [{"type": "text", "text": AIRI_TURN}]},
    ]}).encode()
    body = json.loads(clean_chat(raw))
    assert body["stream"] is True and body["model"] == "cortana"
    assert body["messages"] == [
        {"role": "user", "content": "What time is it?"},
        {"role": "assistant", "content": "It is ten to seven."},
        {"role": "user", "content": "Hello! Please introduce yourself?"},
    ]
    # A malformed tag (the model once wrote '<|ACT {...}>') is removed too.
    body = json.loads(clean_chat(json.dumps({"messages": [
        {"role": "assistant", "content": '<|ACT {"emotion": "neutral"}> I am Cortana.'},
        {"role": "user", "content": "Hi?"}]}).encode()))
    assert body["messages"][0]["content"] == "I am Cortana."
    assert clean_chat(b"not json") == b"not json"


def test_the_proxy_sends_sc_core_only_the_words(avatar):
    body = json.dumps({"stream": False, "messages": [{"role": "system", "content": "AIRI"},
                                                     {"role": "user", "content": AIRI_TURN}]}).encode()
    resp, _ = avatar("POST", "/airi/v1/chat/completions", body=body, headers={"Content-Type": "application/json"})
    assert resp.status == 200
    sent = json.loads(FakeCore.seen[-1][3])
    assert sent["messages"] == [{"role": "user", "content": "Hello! Please introduce yourself?"}]


def test_airi_fixes_are_applied_as_served(avatar):
    for headers in ({}, {"Accept-Encoding": "gzip"}):
        resp, data = avatar("GET", "/airi/assets/auxiliary-DNBG2ed9.js", headers=headers)
        if resp.getheader("Content-Encoding") == "gzip":
            data = gzip.decompress(data)
        assert resp.status == 200 and resp.getheader("Cache-Control") == "no-cache"
        assert b"if (speechOnly.trim() || (speechOnly && buildingMessage.content)) {" in data
        assert b"stale" not in data
        assert b'"airi": "Cortana",' in data and b'"AIRI"' not in data


def test_the_cloud_sign_in_is_hidden(avatar):
    resp, data = avatar("GET", "/airi/assets/pages-CuW_ZXIP.js")
    text = data.decode()
    assert resp.status == 200 and resp.getheader("Cache-Control") == "no-cache"
    assert text.count('style: { display: "none" },') == 2
    button = text.split('title: "Sign in",', 1)[1]
    assert button.index('style: { display: "none" }') < button.index("needsLogin")
    row = text.split("ghost_button_default", 1)[1]
    assert row.index('style: { display: "none" }') < row.index('openPanel("account")')


def test_shim_refreshes_patched_files_once_per_revision(avatar):
    _, data = avatar("GET", "/airi/sc-shim.js")
    shim = data.decode()
    assert "sc/avatar/patch-rev" in shim and "cache: 'reload'" in shim
    # Before the first-visit settings are written, so a new browser is told apart from an old one.
    assert shim.index("sc/avatar/patch-rev") < shim.index("var MARK = 'sc/avatar/settings-v1'")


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


def test_microphone_audio_is_converted_and_transcribed(tmp_path):
    import shutil as sh

    if not sh.which("ffmpeg"):
        pytest.skip("ffmpeg not installed")
    whisper = ThreadingHTTPServer(("127.0.0.1", 0), FakeWhisper)
    _serve(whisper)
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html><head></head></html>", encoding="utf-8")
    cfg = Config(dist=dist, token=TOKEN, host="127.0.0.1", port=0, stt_host="127.0.0.1",
                 stt_port=whisper.server_address[1])
    server = make_server(cfg)
    _serve(server)
    body, ctype = _multipart(_wav())
    conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=30)
    conn.request("POST", "/airi/v1/audio/transcriptions", body=body, headers={"Content-Type": ctype})
    resp = conn.getresponse()
    data = json.loads(resp.read())
    assert resp.status == 200 and data == {"text": "Turn on movie mode."}
    sent = FakeWhisper.got[-1]
    assert b"\x80>\x00\x00" in sent  # 16000 Hz in the WAV header ffmpeg wrote
    conn.request("POST", "/airi/v1/audio/transcriptions", body=b"not audio", headers={"Content-Type": "audio/webm"})
    resp = conn.getresponse()
    resp.read()
    assert resp.status == 400
    conn.close()
    server.shutdown()
    whisper.shutdown()


def test_https_listener_serves_the_page_and_the_ca(tmp_path):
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
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html><head></head><body>AIRI</body></html>", encoding="utf-8")
    cfg = Config(dist=dist, token=TOKEN, host="127.0.0.1", port=0, ca_cert=crt)
    plain = make_server(cfg)
    secure = make_server(cfg, port=0, tls=tls_context(crt, key))
    _serve(plain)
    _serve(secure)
    ctx = ssl.create_default_context(cafile=str(crt))
    conn = http.client.HTTPSConnection("127.0.0.1", secure.server_address[1], context=ctx, timeout=10)
    conn.request("GET", "/airi/")
    resp = conn.getresponse()
    assert resp.status == 200 and b"sc-shim.js" in resp.read()
    conn.close()
    # A client that doesn't trust the certificate is dropped without hurting the server.
    bad = http.client.HTTPSConnection("127.0.0.1", secure.server_address[1], timeout=10,
                                      context=ssl.create_default_context())
    with pytest.raises(ssl.SSLError):
        bad.request("GET", "/airi/")
    # Plain HTTP still works, and offers the CA certificate for phones.
    conn = http.client.HTTPConnection("127.0.0.1", plain.server_address[1], timeout=10)
    conn.request("GET", "/airi/ca.crt")
    resp = conn.getresponse()
    assert resp.status == 200 and resp.read() == crt.read_bytes()
    assert resp.getheader("Content-Type") == "application/x-x509-ca-cert"
    conn.close()
    for s in (plain, secure):
        s.shutdown()
        s.server_close()
