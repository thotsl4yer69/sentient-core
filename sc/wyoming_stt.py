"""sc-wyoming: the Orin's speech-to-text (sc-stt, whisper.cpp on the GPU) for Home Assistant.

Home Assistant's Wyoming integration connects here (TCP, default 0.0.0.0:10300). An Assist
pipeline that uses it hears whole sentences, where speech-to-phrase only knows set phrases,
so anything said to Cortana through Assist gets to her.

Wyoming events are a JSON header line (``type``, ``data``, ``data_length``,
``payload_length``), then that many bytes of extra JSON data, then the payload. This serves
``describe`` -> ``info`` and ``transcribe`` / ``audio-start`` / ``audio-chunk`` / ``audio-stop``
-> ``transcript``. Audio is resampled to 16 kHz mono 16-bit if it arrives otherwise.

Environment: SC_WYOMING_HOST, SC_WYOMING_PORT (0.0.0.0, 10300), SC_WYOMING_STT (sc-stt,
127.0.0.1:18081), SC_WYOMING_ALLOW (client IPs; default Home Assistant's Pi and loopback).
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import time
import wave

import aiohttp
import numpy as np

from sc.voice.speech import _NOISE  # whisper's words for silence ("you", "thank you.")

log = logging.getLogger("sc.wyoming")

ATTRIBUTION = {"name": "whisper.cpp on the Orin (sc-stt)", "url": "https://github.com/ggml-org/whisper.cpp"}
INFO = {
    "asr": [{
        "name": "sc-stt", "attribution": ATTRIBUTION, "installed": True, "version": "1.0",
        "description": "Sentient Core speech-to-text (Whisper on the Orin's GPU)",
        "models": [{"name": "whisper", "languages": ["en"], "attribution": ATTRIBUTION, "installed": True,
                    "description": "whisper.cpp", "version": "1.0"}],
    }],
    "tts": [], "handle": [], "intent": [], "wake": [], "satellite": None,
}


async def read_event(reader: asyncio.StreamReader) -> tuple[str, dict, bytes] | None:
    line = await reader.readline()
    if not line:
        return None
    header = json.loads(line)
    data = dict(header.get("data") or {})
    if header.get("data_length"):
        data.update(json.loads(await reader.readexactly(int(header["data_length"]))))
    payload = await reader.readexactly(int(header["payload_length"])) if header.get("payload_length") else b""
    return str(header.get("type")), data, payload


def write_event(writer: asyncio.StreamWriter, kind: str, data: dict | None = None) -> None:
    body = json.dumps(data or {}, ensure_ascii=False).encode()
    header = {"type": kind, "version": "1.5.4", "data_length": len(body)}
    writer.write(json.dumps(header).encode() + b"\n" + body)


def to_16k_mono(pcm: bytes, rate: int, width: int, channels: int) -> np.ndarray:
    if width != 2:
        raise ValueError(f"only 16-bit audio is supported (got {width * 8}-bit)")
    a = np.frombuffer(pcm, dtype=np.int16)
    if channels > 1:
        a = a.reshape(-1, channels).mean(axis=1).astype(np.int16)
    if rate != 16000 and len(a):
        n = int(round(len(a) * 16000 / rate))
        a = np.interp(np.linspace(0, len(a) - 1, n), np.arange(len(a)), a).astype(np.int16)
    return a


def wav_bytes(a: np.ndarray) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(a.tobytes())
    return buf.getvalue()


class Server:
    def __init__(self, stt: str, allow: frozenset[str]):
        self.stt = stt
        self.allow = allow
        self._http: aiohttp.ClientSession | None = None

    async def http(self) -> aiohttp.ClientSession:
        if self._http is None or self._http.closed:
            self._http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30, connect=3))
        return self._http

    async def transcribe(self, a: np.ndarray, language: str) -> str:
        form = aiohttp.FormData()
        form.add_field("file", wav_bytes(a), filename="utt.wav", content_type="audio/wav")
        form.add_field("response_format", "json")
        form.add_field("temperature", "0.0")
        form.add_field("language", (language or "en").split("-")[0].split("_")[0])
        http = await self.http()
        async with http.post(f"http://{self.stt}/inference", data=form) as r:
            if r.status != 200:
                raise RuntimeError(f"sc-stt HTTP {r.status}: {(await r.text())[:200]}")
            body = await r.json(content_type=None)
        text = " ".join(str(body.get("text", "")).split())
        return "" if _NOISE.match(text) else text

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = (writer.get_extra_info("peername") or ("?",))[0]
        if peer.startswith("::ffff:"):
            peer = peer[7:]
        if self.allow and peer not in self.allow:
            log.warning("refused a connection from %s", peer)
            writer.close()
            return
        language = "en"
        fmt = (16000, 2, 1)
        chunks: list[bytes] = []
        try:
            while True:
                event = await read_event(reader)
                if event is None:
                    break
                kind, data, payload = event
                if kind == "describe":
                    write_event(writer, "info", INFO)
                elif kind == "transcribe":
                    language = str(data.get("language") or "en")
                elif kind == "audio-start":
                    fmt = (int(data.get("rate", 16000)), int(data.get("width", 2)), int(data.get("channels", 1)))
                    chunks = []
                elif kind == "audio-chunk":
                    fmt = (int(data.get("rate", fmt[0])), int(data.get("width", fmt[1])),
                           int(data.get("channels", fmt[2])))
                    chunks.append(payload)
                elif kind == "audio-stop":
                    started = time.monotonic()
                    a = to_16k_mono(b"".join(chunks), *fmt)
                    try:
                        text = await self.transcribe(a, language)
                    except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError) as exc:
                        log.warning("transcription failed: %s", exc)
                        text = ""
                    log.info("%.1f s of audio -> %r in %.2f s", len(a) / 16000, text, time.monotonic() - started)
                    write_event(writer, "transcript", {"text": text, "language": language})
                    chunks = []
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionResetError, ValueError) as exc:
            log.info("connection from %s ended: %s", peer, exc)
        finally:
            writer.close()


async def serve(host: str, port: int, stt: str, allow: frozenset[str]) -> None:
    srv = Server(stt, allow)
    server = await asyncio.start_server(srv.handle, host, port)
    log.info("Wyoming speech-to-text on %s:%d -> sc-stt at %s (allowed: %s)", host, port, stt,
             ",".join(sorted(allow)) or "anyone")
    async with server:
        await server.serve_forever()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    env = os.environ
    allow = frozenset(a.strip() for a in env.get("SC_WYOMING_ALLOW", "192.168.1.143,127.0.0.1,::1").split(",")
                      if a.strip())
    asyncio.run(serve(env.get("SC_WYOMING_HOST", "0.0.0.0"), int(env.get("SC_WYOMING_PORT", "10300")),
                      env.get("SC_WYOMING_STT", "127.0.0.1:18081"), allow))


if __name__ == "__main__":
    main()
