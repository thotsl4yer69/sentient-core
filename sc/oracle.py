"""sc-oracle: the ORACLE crystal ball (ESP32-C3) answered by v3's sc-core.

The old stack's ``orin-oracle`` (deleted 2026-12-12) spoke MQTT only, through the Orin's bridge to
Home Assistant's broker, and this keeps its protocol so the ball needs no new firmware:

    in   orin/oracle/<anything>   a request (bridged in). JSON {"id", "mode", "seeker", "question"}
                                  (also accepted: "text", "prompt", "q", "ask", "name") or plain text.
                                  A question means mode "answer"; none means "fortune". Retained
                                  messages are ignored: only live requests are answered.
    out  orin-ai/oracle/state     {"state": "thinking"|"idle", "id", "ts"} (retained)
    out  orin-ai/oracle/answer    {"id", "mode", "seeker", "text", "reveal", "source", "ms", "model",
                                   "origin", "ts"} (retained: Home Assistant's "Last answer")
    out  orin-ai/oracle/status    "online" / "offline" (retained, last will)

The words come from sc-core's background lane (POST /v1/background/completions, token scope
``background``): the model that is loaded answers, one model at a time, and a person talking to
Cortana always goes first. If sc-core can't answer in time the ball still gets a short answer from a
fixed list ("source": "fallback"), so it never just goes dark. Home Assistant's existing "Oracle
engine (Orin)" device follows the same topics; its discovery is republished on connect.

Settings (sc-oracle.service, /etc/sc/mqtt.env): SC_MQTT_HOST/PORT/USER/PASSWORD, SC_ORACLE_CORE
(127.0.0.1:8770), SC_ORACLE_TOKENS (/etc/sc/tokens, line "oracle background <token>"),
SC_ORACLE_TIMEOUT_S (60).
"""

from __future__ import annotations

import http.client
import json
import logging
import os
import queue
import random
import re
import signal
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from sc.bus import Bus

log = logging.getLogger("sc.oracle")

REQUEST = "orin/oracle/#"
STATE = "orin-ai/oracle/state"
ANSWER = "orin-ai/oracle/answer"
STATUS = "orin-ai/oracle/status"
CONFIG_ERROR = 78
MAX_QUESTION = 300

SYSTEM = (
    "You are the Oracle: a glowing crystal ball on a shelf in Jack's home in Melbourne. You speak in one or "
    "two short sentences (at most 30 words), mysterious, warm and a little playful, like a fairground "
    "fortune teller. Never frightening, never mean, no emoji, no lists, no markdown. Don't mention being an "
    "AI or a model. Write 'text' as the words to show and speak, and 'reveal' as one or two capitalised "
    "words that sum it up (for a question: a lean such as YES, NO, NOT YET or ASK AGAIN)."
)
SCHEMA = {
    "type": "object",
    "properties": {"text": {"type": "string", "maxLength": 240}, "reveal": {"type": "string", "maxLength": 24}},
    "required": ["text", "reveal"],
}
FALLBACK_FORTUNES = [
    ("The mists are thick tonight, but something good is already on its way to you.", "PATIENCE"),
    ("A small kindness you give today comes back to you twice over.", "KINDNESS"),
    ("An old idea of yours is about to find its moment. Keep it close.", "SOON"),
]
FALLBACK_ANSWERS = [
    ("The glass is clouded just now. Ask me again when the house is quiet.", "ASK AGAIN"),
    ("The signs are stirring but not yet settled. Give it a little time.", "NOT YET"),
]


@dataclass
class Request:
    id: str
    mode: str
    seeker: str = ""
    question: str = ""
    origin: str = ""
    received: float = field(default_factory=time.time)


def parse_request(topic: str, payload: bytes) -> Request | None:
    """A request from the ball (or anything else on orin/oracle/#). None if it isn't one."""
    raw = payload.decode("utf-8", "replace").strip()
    last = topic.rsplit("/", 1)[-1].lower()
    if last in ("state", "answer", "status", "config"):  # never answer our own kind of message
        return None
    data: dict = {}
    if raw.startswith("{"):
        try:
            data = json.loads(raw)
        except ValueError:
            data = {}
        if not isinstance(data, dict):
            data = {}
    elif raw:
        data = {"question": raw} if raw.lower() not in ("fortune", "1", "go", "tap", "ask") else {}
    question = ""
    for key in ("question", "text", "prompt", "q", "ask"):
        if isinstance(data.get(key), str) and data[key].strip():
            question = " ".join(data[key].split())[:MAX_QUESTION]
            break
    mode = str(data.get("mode") or "").strip().lower()
    if mode not in ("fortune", "answer", "yesno") or (mode != "fortune" and not question):
        mode = "answer" if question else "fortune"
    seeker = str(data.get("seeker") or data.get("name") or "").strip()[:40]
    rid = str(data.get("id") or f"oracle-{int(time.time() * 1000)}")[:64]
    return Request(id=rid, mode=mode, seeker=seeker, question=question, origin=str(data.get("origin") or last)[:40])


def prompt(req: Request) -> list[dict[str, str]]:
    who = f" The seeker's name is {req.seeker}." if req.seeker else ""
    if req.mode == "fortune":
        ask = "Give the seeker a fresh fortune for today." + who
    elif req.mode == "yesno":
        ask = f"The seeker asks a yes-or-no question: \"{req.question}\". Lean clearly one way." + who
    else:
        ask = f"The seeker asks: \"{req.question}\". Answer it the way an oracle would, with a clear lean." + who
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": ask}]


def clean(text: str) -> str:
    text = re.sub(r"[*_#`~]+", "", text)
    text = re.sub(r"[\U0001F000-\U0001FAFF☀-➿]", "", text)
    return " ".join(text.split())[:240]


class CoreClient:
    def __init__(self, host: str, port: int, token: str, timeout_s: float):
        self.host, self.port, self.token, self.timeout_s = host, port, token, timeout_s

    def ask(self, messages: list[dict[str, str]]) -> dict:
        body = json.dumps({"messages": messages, "max_tokens": 160, "temperature": 0.95, "json_schema": SCHEMA})
        conn = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout_s)
        try:
            conn.request("POST", "/v1/background/completions", body=body,
                         headers={"Authorization": "Bearer " + self.token, "Content-Type": "application/json"})
            resp = conn.getresponse()
            data = json.loads(resp.read() or b"{}")
        finally:
            conn.close()
        if resp.status != 200:
            raise RuntimeError(f"sc-core answered {resp.status}: {str(data)[:200]}")
        out = json.loads(data.get("text") or "{}")
        if not isinstance(out, dict) or not str(out.get("text", "")).strip():
            raise RuntimeError("sc-core's answer had no text")
        return out


def loaded_model(env_file: Path = Path("/etc/sc/llm.env")) -> str:
    try:
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if line.startswith("SC_LLM_MODEL_FILE="):
                return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return ""


class Oracle:
    def __init__(self, bus: Bus, core: CoreClient, *, model=loaded_model):
        self.bus, self.core, self.model = bus, core, model
        self.queue: queue.Queue[Request] = queue.Queue(maxsize=3)
        self._recent: dict[str, float] = {}
        bus.subscribe(REQUEST, self.on_request, retained=False)

    def on_request(self, topic: str, payload: bytes) -> None:
        req = parse_request(topic, payload)
        if req is None:
            return
        now = time.time()
        self._recent = {k: v for k, v in self._recent.items() if now - v < 30}
        if req.id in self._recent:  # the same request twice (QoS 1 redelivery, a double tap)
            return
        self._recent[req.id] = now
        try:
            self.queue.put_nowait(req)
        except queue.Full:
            log.warning("busy: dropped request %s", req.id)

    def answer(self, req: Request) -> dict:
        self.bus.publish(STATE, json.dumps({"state": "thinking", "id": req.id, "ts": int(time.time())}), retain=True)
        started = time.monotonic()
        source = "llm"
        try:
            out = self.core.ask(prompt(req))
            text, reveal = clean(str(out.get("text", ""))), clean(str(out.get("reveal", "")))[:24].upper()
            if not text:
                raise RuntimeError("empty answer")
        except Exception as exc:  # noqa: BLE001 - any failure: the ball must still get an answer
            log.warning("request %s: sc-core did not answer (%s); fallback answer", req.id, exc)
            text, reveal = random.choice(FALLBACK_FORTUNES if req.mode == "fortune" else FALLBACK_ANSWERS)
            source = "fallback"
        ms = int((time.monotonic() - started) * 1000)
        answer = {"id": req.id, "mode": req.mode, "seeker": req.seeker, "text": text, "reveal": reveal,
                  "source": source, "ms": ms, "model": self.model() if source == "llm" else "",
                  "origin": req.origin, "ts": int(time.time())}
        self.bus.publish(ANSWER, json.dumps(answer), retain=True)
        self.bus.publish(STATE, json.dumps({"state": "idle", "id": req.id, "ts": int(time.time())}), retain=True)
        log.info("request %s (%s) answered in %d ms from %s", req.id, req.mode, ms, source)
        return answer

    def run(self, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                req = self.queue.get(timeout=1)
            except queue.Empty:
                continue
            self.answer(req)


def discovery() -> dict[str, dict]:
    """Home Assistant's 'Oracle engine (Orin)' device, now served by sc-oracle."""
    device = {"identifiers": ["orin_ai_oracle_engine"], "name": "Oracle engine (Orin)",
              "manufacturer": "Sentient Core v3", "model": "sc-oracle", "sw_version": "3.0"}
    avail = {"availability_topic": STATUS, "payload_available": "online", "payload_not_available": "offline"}
    return {
        "homeassistant/binary_sensor/orin_ai/oracle_engine/config": {
            "name": "Engine", "unique_id": "orin_ai_oracle_engine_online", "object_id": "oracle_engine",
            "device_class": "connectivity", "state_topic": STATUS, "payload_on": "online", "payload_off": "offline",
            "device": device},
        "homeassistant/sensor/orin_ai/oracle_last_answer/config": {
            "name": "Last answer", "unique_id": "orin_ai_oracle_last_answer", "object_id": "oracle_last_answer",
            "state_topic": ANSWER, "value_template": "{{ value_json.text[:250] }}", "json_attributes_topic": ANSWER,
            "icon": "mdi:crystal-ball", "device": device, **avail},
        "homeassistant/sensor/orin_ai/oracle_response_time/config": {
            "name": "Response time", "unique_id": "orin_ai_oracle_response_ms", "object_id": "oracle_response_time",
            "state_topic": ANSWER, "value_template": "{{ value_json.ms }}", "unit_of_measurement": "ms",
            "device_class": "duration", "state_class": "measurement", "entity_category": "diagnostic",
            "device": device, **avail},
    }


def _token(path: Path, user: str = "oracle") -> str:
    for raw in path.read_text(encoding="utf-8").splitlines():
        parts = raw.split()
        if len(parts) == 3 and parts[0] == user and "background" in parts[1].split("+"):
            return parts[2]
    raise LookupError(f"no '{user} background <token>' line in {path}")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s", stream=sys.stdout)
    env = os.environ
    try:
        token = _token(Path(env.get("SC_ORACLE_TOKENS", "/etc/sc/tokens")))
    except (OSError, LookupError) as exc:
        log.error("can't get the oracle's sc-core token: %s", exc)
        sys.exit(CONFIG_ERROR)
    host, _, port = env.get("SC_ORACLE_CORE", "127.0.0.1:8770").rpartition(":")
    core = CoreClient(host or "127.0.0.1", int(port), token, float(env.get("SC_ORACLE_TIMEOUT_S", "60")))
    bus = Bus(env.get("SC_MQTT_HOST", "127.0.0.1"), int(env.get("SC_MQTT_PORT", "1883")),
              env.get("SC_MQTT_USER", ""), env.get("SC_MQTT_PASSWORD", ""), client_id="sc-oracle",
              will=(STATUS, "offline"))
    oracle = Oracle(bus, core)

    def announce() -> None:
        for topic, cfg in discovery().items():
            bus.publish(topic, json.dumps(cfg), retain=True)
        bus.publish(STATUS, "online", retain=True)

    bus.on_connected = announce
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    bus.start()
    log.info("sc-oracle: listening on %s, answers on %s (sc-core %s)", REQUEST, ANSWER, env.get("SC_ORACLE_CORE",
                                                                                              "127.0.0.1:8770"))
    try:
        oracle.run(stop)
    finally:
        bus.publish(STATUS, "offline", retain=True)
        time.sleep(0.3)
        bus.stop()


if __name__ == "__main__":
    main()
