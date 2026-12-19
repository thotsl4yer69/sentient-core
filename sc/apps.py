"""sc-apps: is each Orin app up? One Home Assistant binary_sensor per app (MQTT discovery).

KEEP's Orin view opens the apps and shows these as live status. Every ``POLL_S`` the web apps get
an HTTP request on 127.0.0.1 (any answer below 500 counts as up: a login page or a 401 is still a
running app) and the background services get ``systemctl is-active``. The result goes out as one
retained JSON message on ``sc/state/apps``; each sensor picks its app out of it.

Entities: ``binary_sensor.orin_app_<id>`` (device_class running, attributes detail and url) and
``sensor.orin_apps_up`` ("12 of 14"). If sc-apps stops, its will marks them unavailable rather than
leaving a stale "running".

Apps that moved off the Orin are listed, one id per line, in ``/etc/sc/apps.hide`` (``SC_APPS_HIDE_FILE``):
they leave the list and their Home Assistant entities are removed, so nothing shows red for an app that
now runs elsewhere. ``RETIRED`` apps are gone from the code too; their old entities are removed the same way.

MQTT goes to the Orin's own mosquitto with the model picker's login (/etc/sc/model-picker.env); the
bridge to Home Assistant already carries ``sc/state/#`` and ``homeassistant/+/sc_orin/#`` out.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("sc.apps")

PREFIX = "homeassistant"
NODE = "sc_orin"
AVAIL = "sc/state/apps/availability"
STATE = "sc/state/apps"
POLL_S = 30
RESEND_S = 300
HTTP_TIMEOUT_S = 5
CONFIG_ERROR = 78
LAN = "192.168.1.160"


@dataclass(frozen=True)
class App:
    id: str
    name: str
    icon: str
    port: int = 0  # web app: probed on http(s)://127.0.0.1:port + path
    path: str = "/"
    https: bool = False
    unit: str = ""  # background service: systemctl is-active
    idle_note: str = ""  # what "not running" means when that is expected

    @property
    def url(self) -> str:
        if not self.port:
            return ""
        return f"{'https' if self.https else 'http'}://{LAN}:{self.port}{self.path}"


APPS: tuple[App, ...] = (
    App("avatar", "ATHENA", "mdi:account-voice", 8780, "/"),
    App("iptv", "IPTV lists", "mdi:television-classic", 8088),
    App("course", "Audio course", "mdi:headphones", 8098),
    App("sonarr", "Sonarr", "mdi:television-box", 8989),
    App("radarr", "Radarr", "mdi:filmstrip", 7878),
    App("prowlarr", "Prowlarr", "mdi:magnify-scan", 9696),
    App("transmission", "Transmission", "mdi:download-network", 9091, "/transmission/web/"),
    App("brain", "Cortana brain", "mdi:brain", unit="sc-core.service"),
    App("llm", "Model server", "mdi:chip", unit="sc-llm.service"),
    App("stt", "Speech-to-text", "mdi:ear-hearing", unit="sc-stt.service"),
    App("voice", "Voice loop", "mdi:microphone-message", unit="sc-voice.service",
        idle_note="Waiting for a USB sound card: it starts by itself when one is plugged into the Orin"),
    App("ha_agent", "HA agent", "mdi:home-assistant", unit="sc-agent.service"),
    App("wyoming", "Wyoming STT", "mdi:waveform", unit="sc-wyoming.service"),
    App("model_picker", "Model picker", "mdi:format-list-bulleted", unit="sc-model-picker.service"),
    App("net", "sc-net", "mdi:lan", unit="sc-net.service"),
    App("oracle", "sc-oracle", "mdi:crystal-ball", unit="sc-oracle.service"),
    App("sdr", "sc-sdr (radio)", "mdi:radio-tower", unit="sc-sdr.service",
        idle_note="Waiting for the RTL-SDR dongle: it starts by itself when one is plugged into the Orin"),
)

# Listed once, removed from the code: their retained discovery configs are cleared on every connect.
# avatar_mic: one ATHENA address now. gods_eye, t3mp3st: paused on the Orin (2026-12-15), to run on the
# ATHENA PC. wire: sc-feed switched off for good (one dashboard: KEEP).
RETIRED: tuple[str, ...] = ("avatar_mic", "gods_eye", "t3mp3st", "wire")
HIDE_FILE = Path(os.environ.get("SC_APPS_HIDE_FILE", "/etc/sc/apps.hide"))


def hidden(path: Path | None = None) -> frozenset[str]:
    """Ids in the hide file (apps that moved off the Orin); none if it is missing."""
    try:
        text = (path or HIDE_FILE).read_text(encoding="utf-8")
    except OSError:
        return frozenset()
    return frozenset(w for line in text.splitlines() if (w := line.split("#", 1)[0].strip()))


def listed(apps: tuple[App, ...] = APPS, hide: frozenset[str] | None = None) -> tuple[App, ...]:
    """The apps that run on the Orin now: APPS minus the hide file."""
    gone = hidden() if hide is None else hide
    return tuple(a for a in apps if a.id not in gone)


def removals(apps: tuple[App, ...] = APPS, hide: frozenset[str] | None = None) -> list[str]:
    """Discovery topics to clear (empty retained payload): retired apps and hidden ones."""
    gone = set(RETIRED) | (hidden() if hide is None else set(hide))
    known = {a.id for a in apps} | set(RETIRED)
    return [f"{PREFIX}/binary_sensor/{NODE}/app_{i}/config" for i in sorted(gone & known)]


def device() -> dict:
    return {"identifiers": [NODE], "name": "Orin", "manufacturer": "Sentient Core v3", "model": "Jetson Orin Nano"}


def discovery(apps: tuple[App, ...] = APPS) -> dict[str, dict]:
    avail = [{"topic": AVAIL}]
    out: dict[str, dict] = {}
    for a in apps:
        out[f"{PREFIX}/binary_sensor/{NODE}/app_{a.id}/config"] = {
            "name": a.name, "unique_id": f"{NODE}_app_{a.id}",
            "default_entity_id": f"binary_sensor.orin_app_{a.id}",
            "device_class": "running", "icon": a.icon, "state_topic": STATE,
            "value_template": f"{{{{ 'ON' if value_json.{a.id}.up else 'OFF' }}}}",
            "json_attributes_topic": STATE,
            "json_attributes_template": f"{{{{ value_json.{a.id} | tojson }}}}",
            "availability": avail, "device": device(),
        }
    out[f"{PREFIX}/sensor/{NODE}/apps_up/config"] = {
        "name": "Apps up", "unique_id": f"{NODE}_apps_up", "default_entity_id": "sensor.orin_apps_up",
        "icon": "mdi:apps", "state_topic": STATE,
        "value_template": "{{ value_json._summary.text }}",
        "json_attributes_topic": STATE,
        "json_attributes_template": "{{ value_json._summary | tojson }}",
        "availability": avail, "device": device(),
    }
    return out


# ── probes ───────────────────────────────────────────────────────────────
_NO_VERIFY = ssl.create_default_context()
_NO_VERIFY.check_hostname = False
_NO_VERIFY.verify_mode = ssl.CERT_NONE  # the avatar's :8781 certificate is self-made


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # a 30x is an answer: the app is up
        return None


def http_probe(app: App) -> tuple[bool, str]:
    url = f"{'https' if app.https else 'http'}://127.0.0.1:{app.port}{app.path}"
    opener = urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=_NO_VERIFY))
    t0 = time.monotonic()
    try:
        with opener.open(url, timeout=HTTP_TIMEOUT_S) as r:
            code = r.status
    except urllib.error.HTTPError as exc:
        code = exc.code
    except (OSError, ValueError) as exc:
        reason = getattr(exc, "reason", exc)
        return False, f"No answer on :{app.port} ({reason})"[:200]
    ms = int((time.monotonic() - t0) * 1000)
    return code < 500, f"HTTP {code} in {ms} ms"


def unit_probe(app: App) -> tuple[bool, str]:
    try:
        proc = subprocess.run(["systemctl", "is-active", app.unit], capture_output=True, text=True,
                              timeout=10, check=False)
        state = proc.stdout.strip() or "unknown"
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"systemctl failed ({exc})"[:200]
    return state == "active", state


def check(apps: tuple[App, ...] = APPS, http=http_probe, unit=unit_probe) -> dict:
    """{id: {up, name, detail, url, note}, _summary: {up, total, text, down}}."""
    out: dict = {}
    down: list[str] = []
    expected_idle = 0
    for a in apps:
        up, detail = (http if a.port else unit)(a)
        out[a.id] = {"up": up, "name": a.name, "detail": detail, "url": a.url, "note": "" if up else a.idle_note}
        if not up:
            if a.idle_note:
                expected_idle += 1
            else:
                down.append(a.name)
    n_up = sum(1 for r in out.values() if r["up"])
    total = len(apps) - expected_idle  # an app meant to be idle doesn't count against "all up"
    out["_summary"] = {"up": n_up, "total": total, "down": down, "text": f"{min(n_up, total)} of {total} up"}
    return out


def _env(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out


class Reporter:
    """Publishes discovery once per connection and the state when up/down changes (or every RESEND_S)."""

    def __init__(self, publish, apps: tuple[App, ...] | None = None, http=http_probe, unit=unit_probe,
                 gone: list[str] | None = None):
        self.publish, self.http, self.unit = publish, http, unit
        self.apps = listed() if apps is None else apps
        self.gone = removals() if gone is None else gone
        self._last: str | None = None
        self._last_t = 0.0

    def announce(self) -> None:
        for topic in self.gone:  # Home Assistant deletes an entity whose retained config is empty
            self.publish(topic, "", True)
        for topic, payload in discovery(self.apps).items():
            self.publish(topic, json.dumps(payload), True)
        self._last = None

    def tick(self, now: float | None = None) -> dict:
        now = time.monotonic() if now is None else now
        state = check(self.apps, self.http, self.unit)
        # detail carries the response time, so compare up/down only: no publish every poll
        key = json.dumps({k: v["up"] for k, v in state.items() if k != "_summary"}, sort_keys=True)
        if key != self._last or now - self._last_t >= RESEND_S:
            self.publish(STATE, json.dumps(state, sort_keys=True), True)
            self._last, self._last_t = key, now
        return state


def main() -> None:
    import paho.mqtt.client as mqtt

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stdout)
    env_path = Path(os.environ.get("SC_APPS_ENV", "/etc/sc/model-picker.env"))
    try:
        cfg = _env(env_path)
    except OSError as exc:
        log.error("can't read %s: %s", env_path, exc)
        sys.exit(CONFIG_ERROR)

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="sc-apps")
    if cfg.get("SC_MQTT_USER"):
        client.username_pw_set(cfg["SC_MQTT_USER"], cfg.get("SC_MQTT_PASSWORD"))
    client.will_set(AVAIL, "offline", qos=1, retain=True)
    client.reconnect_delay_set(1, 60)

    def publish(topic: str, payload: str, retain: bool) -> None:
        client.publish(topic, payload, qos=1, retain=retain)

    rep = Reporter(publish)

    def on_connect(c, userdata, flags, reason, properties=None):
        if reason.is_failure:
            log.warning("MQTT connect refused: %s", reason)
            return
        log.info("connected to MQTT")
        c.publish(AVAIL, "online", qos=1, retain=True)
        rep.announce()
        rep.tick()

    client.on_connect = on_connect
    client.connect_async(cfg.get("SC_MQTT_HOST", "127.0.0.1"), int(cfg.get("SC_MQTT_PORT", "1883")), keepalive=60)
    client.loop_start()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        while True:
            time.sleep(POLL_S)
            if client.is_connected():
                state = rep.tick()
                if state["_summary"]["down"]:
                    log.info("down: %s", ", ".join(state["_summary"]["down"]))
    except KeyboardInterrupt:
        pass
    finally:
        try:
            client.publish(AVAIL, "offline", qos=1, retain=True).wait_for_publish(3)
        except (RuntimeError, ValueError):
            pass
        client.disconnect()
        client.loop_stop()


if __name__ == "__main__":
    main()
