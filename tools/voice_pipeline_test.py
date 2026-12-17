"""Voice pipeline test on nano-desktop without a microphone: every stage sc-voice uses, fed with speech
synthesised on the Orin. Run as the sc user with v3's venv:

  sudo -u sc /opt/sc/venv/bin/python tools/voice_pipeline_test.py

1. a Piper voice (not the assistant's) says "Hey Jarvis" + a question
2. the wake word model must fire on "Hey Jarvis" and stay quiet on silence
3. whisper-server (sc-stt) transcribes the question
4. sc-core answers it as a voice turn for jack, marked sc_origin="test" so the
   turn is never logged or remembered (Phase 5 test sealing)
5. the assistant's Piper voice speaks the answer (audio length checked)
Only the microphone and speaker hardware are not exercised.
"""
import asyncio
import sys
import time
from pathlib import Path

import numpy as np

from sc.voice.config import load_voice_settings
from sc.voice.core_client import CoreClient
from sc.voice.speech import PiperTTS, WhisperClient
from sc.voice.wake import WakeWord

RATE, FRAME = 16000, 1280
QUESTION = "What is the capital of France?"


def to16k(pcm_bytes: bytes, rate: int) -> np.ndarray:
    x = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32)
    n = int(len(x) * RATE / rate)
    y = np.interp(np.linspace(0, len(x) - 1, n), np.arange(len(x)), x)
    return y.astype(np.int16)


def max_wake(ww: WakeWord, pcm: np.ndarray) -> float:
    ww.reset()
    best = 0.0
    for i in range(0, len(pcm) - FRAME + 1, FRAME):
        best = max(best, ww.score(pcm[i:i + FRAME]))
    return best


async def main() -> int:
    s = load_voice_settings(Path("/etc/sc/voice.toml"))
    voices = sorted(p for p in Path(s.tts_voice).parent.glob("*.onnx") if p != Path(s.tts_voice))
    person = PiperTTS(voices[0] if voices else Path(s.tts_voice), deterministic=True)
    print(f"person voice: {(voices[0] if voices else Path(s.tts_voice)).name}, assistant voice: {Path(s.tts_voice).name}")
    silence = np.zeros(RATE, dtype=np.int16)
    wake_pcm = np.concatenate([silence, to16k(await person.synth("Hey Jarvis."), person.rate), silence])
    q_pcm = to16k(await person.synth(QUESTION), person.rate)

    ok = True
    ww = WakeWord(s.wake_model, s.oww_models_dir, s.wake_threshold)
    hit, quiet = max_wake(ww, wake_pcm), max_wake(ww, np.zeros(RATE * 3, dtype=np.int16))
    w_ok = hit >= s.wake_threshold and quiet < s.wake_threshold
    ok &= w_ok
    print(f"{'PASS' if w_ok else 'FAIL'} wake word {ww.name}: 'Hey Jarvis' scored {hit:.2f}, silence {quiet:.2f} (threshold {s.wake_threshold})")

    stt = WhisperClient(s.stt_url, s.stt_timeout_s, s.stt_prompt)
    t0 = time.monotonic()
    text = await stt.transcribe(q_pcm)
    stt_s = time.monotonic() - t0
    t_ok = "capital" in text.lower() and "france" in text.lower()
    ok &= t_ok
    print(f"{'PASS' if t_ok else 'FAIL'} speech to text in {stt_s:.2f}s: {text!r}")
    await stt.close()

    token = Path(s.token_file).read_text().strip()
    core = CoreClient(s.core_url, token, s.speaker, s.participants, origin="test")
    t0 = time.monotonic()
    first, parts = None, []
    async for chunk in core.stream(text or QUESTION):
        if first is None and chunk.strip():
            first = time.monotonic() - t0
        parts.append(chunk)
    await core.close()
    answer = "".join(parts).strip()
    a_ok = "paris" in answer.lower()
    ok &= a_ok
    print(f"{'PASS' if a_ok else 'FAIL'} sc-core voice turn, first text {first or -1:.2f}s: {answer[:160]!r}")

    tts = PiperTTS(Path(s.tts_voice), s.tts_length_scale)
    t0 = time.monotonic()
    audio = await tts.synth(answer or "No answer.")
    secs = len(audio) / 2 / tts.rate
    s_ok = secs > 0.5
    ok &= s_ok
    print(f"{'PASS' if s_ok else 'FAIL'} text to speech: {secs:.1f}s of audio in {time.monotonic() - t0:.2f}s")
    print("RESULT", "PASS" if ok else "FAIL", "(mic and speaker hardware not tested)")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
