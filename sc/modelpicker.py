"""sc-model-picker: the Orin's model as a Home Assistant select (MQTT discovery).

Home Assistant shows ``select.orin_model`` (options: the models in /etc/sc/models.conf whose file
is present) and ``sensor.orin_model_status``. Picking an option runs ``sc-model use ID``: one model
at a time, a test answer before it is kept, the previous model put back on failure. A switch made
with ``sudo sc-model use`` on the Orin shows up in Home Assistant within ``POLL_S``.

MQTT goes to the Orin's own mosquitto; its bridge to Home Assistant's broker carries
``sc/state/#`` and ``homeassistant/+/sc_orin/#`` out and ``sc/cmd/#`` in (deploy/v3/README.md, 14).

The ATHENA screen (sc-avatar) uses the same picker over loopback HTTP (``SC_PICKER_HTTP``, default
127.0.0.1:8773; empty turns it off): ``GET /models`` -> {models: [{id, label}], current, status, busy}
and ``POST /use {"id": ...}``. One picker, so Home Assistant and ATHENA never switch against each other.

Runs as root (sc-model restarts sc-llm). Settings: /etc/sc/model-picker.env (root, 0600):
    SC_MQTT_HOST=127.0.0.1  SC_MQTT_PORT=1883  SC_MQTT_USER=sc-model  SC_MQTT_PASSWORD=...
"""

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

log = logging.getLogger("sc.modelpicker")

PREFIX = "homeassistant"
NODE = "sc_orin"
AVAIL = "sc/state/availability"
STATE = "sc/state/model"
STATUS = "sc/state/model_status"
COMMAND = "sc/cmd/model"
POLL_S = 20
SWITCH_TIMEOUT_S = 900
CONFIG_ERROR = 78


@dataclass(frozen=True)
class Model:
    id: str
    file: str
    label: str
    mmproj: str = ""    # vision encoder GGUF (Phase 9); "" = text-only model


def read_models(conf: Path, models_dir: Path) -> list[Model]:
    """models.conf entries (``ID FILE CTX LABEL...``) whose file is present, in file order."""
    out: list[Model] = []
    labels: set[str] = set()
    for raw in conf.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 3)
        if len(parts) < 3 or not (models_dir / parts[1]).is_file():
            continue
        rest = parts[3].strip() if len(parts) == 4 else ""
        mmproj = ""
        # Optional mmproj=FILE token right after CTX (Phase 9 vision models):
        # ID FILE CTX mmproj=FILE LABEL...  A vision model whose encoder file
        # is missing is not offered, same as a missing model file.
        if rest.startswith("mmproj="):
            token, _, rest = rest.partition(" ")
            mmproj = token.removeprefix("mmproj=")
            rest = rest.strip()
            if not mmproj or not (models_dir / mmproj).is_file():
                continue
        label = rest or parts[0]
        if label in labels:  # Home Assistant options must be unique
            label = f"{label} ({parts[0]})"
        labels.add(label)
        out.append(Model(parts[0], parts[1], label, mmproj))
    return out


def loaded_file(env_file: Path) -> str:
    value = ""
    for raw in env_file.read_text(encoding="utf-8").splitlines():
        if raw.startswith("SC_LLM_MODEL_FILE="):
            value = raw.split("=", 1)[1].strip()
    return value


def discovery(models: list[Model], url: str | None) -> dict[str, dict]:
    device = {"identifiers": [NODE], "name": "Orin", "manufacturer": "Sentient Core v3",
              "model": "Jetson Orin Nano"}
    if url:
        device["configuration_url"] = url
    avail = [{"topic": AVAIL}]
    return {
        f"{PREFIX}/select/{NODE}/model/config": {
            "name": "Model", "unique_id": f"{NODE}_model", "default_entity_id": "select.orin_model",
            "command_topic": COMMAND, "state_topic": STATE, "options": [m.label for m in models],
            "availability": avail, "icon": "mdi:brain", "device": device,
        },
        f"{PREFIX}/sensor/{NODE}/model_status/config": {
            "name": "Model status", "unique_id": f"{NODE}_model_status",
            "default_entity_id": "sensor.orin_model_status", "state_topic": STATUS,
            "availability": avail, "icon": "mdi:progress-check", "device": device,
        },
    }


class Picker:
    """The MQTT side is injected (``publish(topic, payload, retain)``) so the logic is testable."""

    def __init__(self, conf: Path, models_dir: Path, env_file: Path, sc_model: list[str], publish, url=None):
        self.conf, self.models_dir, self.env_file, self.sc_model = conf, models_dir, env_file, sc_model
        self.publish = publish
        self.url = url
        self.models: list[Model] = []
        self.current: Model | None = None
        self.status = "Ready"
        self.busy = False
        self.queued: Model | None = None
        self.lock = threading.Lock()
        self._sent_discovery: str | None = None
        self._sent_state: str | None = None

    # ── state out ────────────────────────────────────────────────────────
    def refresh(self, force: bool = False) -> None:
        """Re-read models.conf and llm.env; publish what changed (everything when force)."""
        with self.lock:
            self.models = read_models(self.conf, self.models_dir)
            file = loaded_file(self.env_file)
            self.current = next((m for m in self.models if m.file == file), None)
            disc = discovery(self.models, self.url)
            blob = json.dumps(disc, sort_keys=True)
            if force or blob != self._sent_discovery:
                for topic, payload in disc.items():
                    self.publish(topic, json.dumps(payload), True)
                self._sent_discovery = blob
                force = True
            state = self.current.label if self.current else ""
            if force or state != self._sent_state:
                if state:
                    self.publish(STATE, state, True)
                self._sent_state = state
                self.publish(STATUS, self.status, True)

    def refresh_models_only(self) -> None:
        """Read models.conf and llm.env without publishing (before MQTT is connected)."""
        with self.lock:
            self.models = read_models(self.conf, self.models_dir)
            file = loaded_file(self.env_file)
            self.current = next((m for m in self.models if m.file == file), None)

    def set_status(self, text: str) -> None:
        self.status = text
        self.publish(STATUS, text, True)

    # ── commands in ──────────────────────────────────────────────────────
    def command(self, payload: str) -> threading.Thread | None:
        """A choice from Home Assistant (an option label, or a model id)."""
        payload = payload.strip()
        with self.lock:
            want = next((m for m in self.models if payload in (m.label, m.id)), None)
            if want is None:
                log.warning("ignored unknown model %r", payload[:80])
                return None
            if self.busy:
                self.queued = want  # the latest choice wins once the running switch ends
                return None
            if self.current and want.id == self.current.id:
                self._sent_state = None  # Home Assistant may be showing an option it never got: re-send
            else:
                self.busy = True
                t = threading.Thread(target=self._switch, args=(want,), daemon=True)
                t.start()
                return t
        self.refresh()
        return None

    def _switch(self, want: Model) -> None:
        while want is not None:
            self.set_status(f"Switching to {want.label}")
            log.info("switching to %s", want.id)
            try:
                proc = subprocess.run([*self.sc_model, "use", want.id], capture_output=True, text=True,
                                      timeout=SWITCH_TIMEOUT_S, check=False)
                ok, detail = proc.returncode == 0, (proc.stderr or proc.stdout).strip().splitlines()
            except (OSError, subprocess.TimeoutExpired) as exc:
                ok, detail = False, [str(exc)]
            if ok:
                self.status = "Ready"
                log.info("now on %s", want.id)
            else:
                reason = next((d for d in reversed(detail) if d.startswith("sc-model:")), detail[-1] if detail else "")
                self.status = f"Failed: {want.label}. {reason.removeprefix('sc-model: ')}"[:240]
                log.warning("switch to %s failed: %s", want.id, " | ".join(detail[-5:]))
            self.refresh(force=True)
            with self.lock:
                want, self.queued = self.queued, None
                if want is not None and self.current and want.id == self.current.id:
                    want = None
                if want is None:
                    self.busy = False


    def snapshot(self) -> dict:
        """What the ATHENA screen shows: the models, which is loaded, and how a switch is going."""
        with self.lock:
            return {"models": [{"id": m.id, "label": m.label, "vision": bool(m.mmproj)}
                               for m in self.models],
                    "current": self.current.id if self.current else None,
                    "status": self.status, "busy": self.busy}


def http_server(picker: Picker, host: str, port: int) -> ThreadingHTTPServer:
    """Loopback HTTP for sc-avatar: GET /models, POST /use {"id"}. Not reachable from the LAN."""

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args) -> None:
            pass

        def _reply(self, code: int, payload: dict) -> None:
            body = json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if self.path.split("?")[0] == "/models":
                self._reply(200, picker.snapshot())
            else:
                self._reply(404, {"error": {"message": "not here"}})

        def do_POST(self) -> None:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if self.path != "/use" or not 0 <= length <= 4096:
                self.close_connection = True
                self._reply(404 if self.path != "/use" else 413, {"error": {"message": "bad request"}})
                return
            try:
                want = str(json.loads(self.rfile.read(length) or b"{}").get("id") or "")
            except (ValueError, AttributeError):
                want = ""
            if not any(m["id"] == want for m in picker.snapshot()["models"]):
                self._reply(400, {"error": {"message": f"No model {want[:60]!r} here."}})
                return
            log.info("ATHENA asked for %s", want)
            picker.command(want)
            self._reply(202, picker.snapshot())

    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    return server


def _env(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def main() -> None:
    import paho.mqtt.client as mqtt

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stdout)
    env_path = Path(os.environ.get("SC_PICKER_ENV", "/etc/sc/model-picker.env"))
    try:
        cfg = _env(env_path)
    except OSError as exc:
        log.error("can't read %s: %s", env_path, exc)
        sys.exit(CONFIG_ERROR)
    conf = Path(os.environ.get("SC_MODELS_CONF", "/etc/sc/models.conf"))
    if not conf.is_file():
        log.error("no model list at %s", conf)
        sys.exit(CONFIG_ERROR)

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="sc-model-picker")
    if cfg.get("SC_MQTT_USER"):
        client.username_pw_set(cfg["SC_MQTT_USER"], cfg.get("SC_MQTT_PASSWORD"))
    client.will_set(AVAIL, "offline", qos=1, retain=True)
    client.reconnect_delay_set(1, 60)

    def publish(topic: str, payload: str, retain: bool) -> None:
        client.publish(topic, payload, qos=1, retain=retain)

    picker = Picker(conf, Path(os.environ.get("SC_MODELS_DIR", "/opt/sc/models")),
                    Path(os.environ.get("SC_LLM_ENV", "/etc/sc/llm.env")),
                    [os.environ.get("SC_MODEL_BIN", "/usr/local/sbin/sc-model")], publish,
                    url=cfg.get("SC_PICKER_URL") or None)

    picker.refresh_models_only()
    api = os.environ.get("SC_PICKER_HTTP", "127.0.0.1:8773").strip()
    if api:
        host, _, port = api.rpartition(":")
        try:
            srv = http_server(picker, host or "127.0.0.1", int(port))
            threading.Thread(target=srv.serve_forever, name="http", daemon=True).start()
            log.info("ATHENA's model API on http://%s/", api)
        except (OSError, ValueError) as exc:
            log.warning("model API on %s not started: %s", api, exc)

    def on_connect(c, userdata, flags, reason, properties=None):
        if reason.is_failure:
            log.warning("MQTT connect refused: %s", reason)
            return
        log.info("connected to MQTT %s:%s", cfg.get("SC_MQTT_HOST", "127.0.0.1"), cfg.get("SC_MQTT_PORT", "1883"))
        c.subscribe(COMMAND, qos=1)
        c.publish(AVAIL, "online", qos=1, retain=True)
        picker.refresh(force=True)

    def on_message(c, userdata, msg):
        picker.command(msg.payload.decode("utf-8", "replace"))

    client.on_connect = on_connect
    client.on_message = on_message
    client.connect_async(cfg.get("SC_MQTT_HOST", "127.0.0.1"), int(cfg.get("SC_MQTT_PORT", "1883")), keepalive=60)
    client.loop_start()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # run the finally below on systemctl stop
    try:
        while True:
            time.sleep(POLL_S)
            try:
                if client.is_connected():
                    picker.refresh()
                else:
                    picker.refresh_models_only()  # ATHENA still sees a switch made with sc-model
            except OSError as exc:
                log.warning("refresh failed: %s", exc)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            client.publish(AVAIL, "offline", qos=1, retain=True).wait_for_publish(3)
        except (RuntimeError, ValueError):
            pass  # not connected: the broker sends the will ("offline") instead
        client.disconnect()
        client.loop_stop()


if __name__ == "__main__":
    main()
