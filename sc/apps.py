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

Phase 8 adds ONE truthful Cortana sensor, ``sensor.cortana_status``
(ready/degraded/down), published retained on ``sc/state/cortana``. It lives
here, not in sc-core, on purpose: sc-apps is independent of the brain, so it
can still say "down" when sc-core cannot speak for itself. The state is
derived in one place (:func:`derive_cortana`) from the app probes above,
sc-core's own ``/healthz`` (model + memory health, active turn) and a
read-only look at her task tables (download watches, open loops, pending
confirmations) in the SQLite database — so the dashboard shows one Cortana
line with her current task and downloading titles instead of several probes
that can contradict each other. Published wording is plain household
language: no HTTP codes, no unit names, no jargon (the app ``detail``
attribute is plain too — "Running" / "Not answering" / "Stopped" /
"Off on purpose").

MQTT goes to the Orin's own mosquitto with the model picker's login (/etc/sc/model-picker.env); the
bridge to Home Assistant already carries ``sc/state/#`` and ``homeassistant/+/sc_orin/#`` out,
so ``sc/state/cortana`` needs no new bridge topic (verify live).
"""

from __future__ import annotations

import json
import logging
import os
import signal
import sqlite3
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
CORTANA_STATE = "sc/state/cortana"
# Where sc-core answers health, and where her task tables live. Both are
# loopback/local defaults from sc/config.py; override in the sc-apps unit
# environment if sc.toml moves them (SC_CORTANA_HEALTH_URL / SC_DB_PATH).
HEALTH_URL = "http://127.0.0.1:8770/healthz"
DB_PATH = "/var/lib/sc/sc.db"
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
    # The one Cortana line (Phase 8): state ready|degraded|down, everything
    # else (label, reason, current_task, open_loops, downloading,
    # recently_added, model, updated) as attributes of the same payload.
    out[f"{PREFIX}/sensor/{NODE}/cortana_status/config"] = {
        "name": "Cortana", "unique_id": f"{NODE}_cortana_status",
        "default_entity_id": "sensor.cortana_status",
        "icon": "mdi:account-voice", "state_topic": CORTANA_STATE,
        "value_template": "{{ value_json.state }}",
        "json_attributes_topic": CORTANA_STATE,
        "json_attributes_template": "{{ value_json | tojson }}",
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
    """(up, plain detail). The detail is shown on dashboards, so it says
    "Running" / "Not answering" — never an HTTP code (Phase 8). The code
    still decides up/down internally: any answer below 500 is a running app."""
    url = f"{'https' if app.https else 'http'}://127.0.0.1:{app.port}{app.path}"
    opener = urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=_NO_VERIFY))
    try:
        with opener.open(url, timeout=HTTP_TIMEOUT_S) as r:
            code = r.status
    except urllib.error.HTTPError as exc:
        code = exc.code
    except (OSError, ValueError):
        return False, "Not answering"
    return (code < 500), ("Running" if code < 500 else "Not answering")


def unit_probe(app: App) -> tuple[bool, str]:
    try:
        proc = subprocess.run(["systemctl", "is-active", app.unit], capture_output=True, text=True,
                              timeout=10, check=False)
        state = proc.stdout.strip() or "unknown"
    except (OSError, subprocess.TimeoutExpired):
        return False, "Stopped"
    return state == "active", ("Running" if state == "active" else "Stopped")


def check(apps: tuple[App, ...] = APPS, http=http_probe, unit=unit_probe) -> dict:
    """{id: {up, name, state, detail, url, note}, _summary: {up, total, text, down}}.

    ``state``/``detail`` are plain dashboard words (Phase 8): Running,
    Not answering, Stopped, or Off on purpose for an app meant to be idle.
    """
    out: dict = {}
    down: list[str] = []
    expected_idle = 0
    for a in apps:
        up, detail = (http if a.port else unit)(a)
        if not up and a.idle_note:
            detail = "Off on purpose"
        out[a.id] = {"up": up, "name": a.name, "state": detail, "detail": detail,
                     "url": a.url, "note": "" if up else a.idle_note}
        if not up:
            if a.idle_note:
                expected_idle += 1
            else:
                down.append(a.name)
    n_up = sum(1 for r in out.values() if r["up"])
    total = len(apps) - expected_idle  # an app meant to be idle doesn't count against "all up"
    out["_summary"] = {"up": n_up, "total": total, "down": down, "text": f"{min(n_up, total)} of {total} up"}
    return out


# ── one truthful Cortana state (Phase 8) ─────────────────────────────────
# Derivation, in one place, so no dashboard probe can contradict another:
#
#   down     sc-core is not running and not answering health. Nothing else
#            matters; current task/loops are reported as last known only
#            via the counts, never as live work.
#   degraded she is up but something she needs is not: health answers but
#            reports degraded (model not answering / memory problem), or
#            the service runs but health does not answer (starting/stuck),
#            or her task tables cannot be read.
#   ready    health answers ok. A unit probe disagreeing (model served
#            from elsewhere, brain started by hand) does not override a
#            healthy answer — health is the stronger evidence she works.
#
# A failed/stalled download is NOT degraded: that is a task outcome she
# already notices about, not Cortana being unwell.

_LABELS = {"ready": "Ready", "degraded": "Degraded", "down": "Down"}
_TURN_WORDS = {"voice": "Talking with someone", "chat": "Answering a message",
               "background": "Working in the background"}
_WATCH_WORDS = {"searching": "looking for it", "downloading": "downloading",
                "verifying": "checking it arrived"}


def _title(title: str, year) -> str:
    return f"{title} ({year})" if year else str(title)


def read_loops(db_path: str = DB_PATH, *, now: float | None = None) -> dict | None:
    """Her open work, read-only from the SQLite task tables.

    Returns None when the database cannot be read at all (missing file,
    no permission, corrupt) — the caller words that as degraded, because
    "no downloads" would be a guess. A table that does not exist yet
    (older build) is simply empty: that part of her is not installed,
    not broken. Never writes; ``mode=ro`` also means a locked/being-
    written database still reads under WAL.
    """
    now = time.time() if now is None else now
    try:
        db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2)
    except sqlite3.Error:
        return None
    try:
        tables = {r[0] for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        loops: dict = {"downloading": [], "recently_added": [], "ready_recent": [],
                       "waiting_confirmation": 0, "open_loops": 0, "next_timer": None}
        if "request_watches" in tables:
            for kind, title, year, state, progress in db.execute(
                    "SELECT kind, title, year, state, progress FROM request_watches "
                    "WHERE notified IS NULL ORDER BY created LIMIT 10"):
                loops["downloading"].append({
                    "title": _title(title, year), "kind": kind,
                    "state": _WATCH_WORDS.get(state, "in progress"),
                    "progress_pct": round(100 * float(progress or 0))})
            for kind, title, year, state, notified in db.execute(
                    "SELECT kind, title, year, state, notified FROM request_watches "
                    "WHERE notified IS NOT NULL AND notified>=? "
                    "AND state IN ('ready', 'ready_unverified') "
                    "ORDER BY notified DESC LIMIT 10", (now - 7 * 86400,)):
                entry = {"title": _title(title, year), "kind": kind,
                         "ready_at": int(notified)}
                if state == "ready":
                    loops["recently_added"].append(entry)
                if notified >= now - 86400:
                    loops["ready_recent"].append(entry)
        if "pending_actions" in tables:
            loops["waiting_confirmation"] = db.execute(
                "SELECT COUNT(*) FROM pending_actions "
                "WHERE resolved IS NULL AND expires>?", (now,)).fetchone()[0]
        if "open_loops_store" in tables:
            loops["open_loops"] = db.execute(
                "SELECT COUNT(*) FROM open_loops_store WHERE state='open'").fetchone()[0]
        if "timers" in tables:
            row = db.execute(
                "SELECT label, due FROM timers WHERE fired IS NULL "
                "AND cancelled IS NULL ORDER BY due LIMIT 1").fetchone()
            if row:
                loops["next_timer"] = {"label": str(row[0])[:80], "due": int(row[1])}
        # Open loops = promises/downloads she is carrying (open_loops_store
        # already includes a row per live download) + live confirmations
        # waiting on a person. Timers are shown separately, not counted:
        # a timer is a clock, not a loop she owes follow-through on.
        loops["open_loops"] += loops["waiting_confirmation"]
        return loops
    except sqlite3.Error:
        return None
    finally:
        db.close()


def fetch_health(url: str = HEALTH_URL) -> dict | None:
    """sc-core /healthz as a dict, or None when it does not answer.

    A degraded core answers 503 with the same JSON body, so an HTTP error
    with a JSON body is still an answer. No auth: loopback only, and when
    sc-core is LAN-exposed the unauthenticated body is just {"status": …},
    which still derives correctly (model/task detail then comes from the
    probes and task tables)."""
    try:
        with urllib.request.urlopen(url, timeout=HTTP_TIMEOUT_S) as r:
            body = json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read().decode("utf-8", "replace"))
        except (ValueError, OSError):
            return None
    except (OSError, ValueError):
        return None
    return body if isinstance(body, dict) else None


def derive_cortana(apps_state: dict, health: dict | None, loops: dict | None,
                   *, now: float | None = None) -> dict:
    """The single sensor.cortana_status payload. Pure: probes + health +
    loops in, plain words out. No HTTP codes or unit names anywhere."""
    now = time.time() if now is None else now
    brain_up = bool(apps_state.get("brain", {}).get("up"))
    reasons: list[str] = []
    if health is None and not brain_up:
        state = "down"
        reasons.append("Cortana is not running")
    elif health is None:
        state = "degraded"
        reasons.append("Cortana is running but not answering yet")
    elif health.get("status") != "ok":
        state = "degraded"
        llm = health.get("llm") or {}
        if llm and not llm.get("ok", True):
            reasons.append("her model is not answering")
        if health.get("db") not in (None, "ok"):
            reasons.append("her memory store has a problem")
        if not reasons:
            reasons.append("she reports a problem")
    else:
        state = "ready"
    if state != "down" and loops is None:
        if state == "ready":
            state = "degraded"
        reasons.append("her task list cannot be read")
    loops = loops or {"downloading": [], "recently_added": [], "ready_recent": [],
                      "waiting_confirmation": 0, "open_loops": 0, "next_timer": None}
    downloading = loops["downloading"]
    # Current task: what she is doing right now first, then work she is
    # carrying. Down means no live task, whatever the tables last said.
    current = ""
    if state != "down":
        active = (health or {}).get("active_turn") or {}
        if active.get("kind"):
            current = _TURN_WORDS.get(active["kind"], "Answering someone")
        elif downloading:
            first = downloading[0]
            current = (f"Downloading {first['title']} "
                       f"({first['progress_pct']}%)" if first["state"] == "downloading"
                       else f"Getting {first['title']} — {first['state']}")
            if len(downloading) > 1:
                current += f", and {len(downloading) - 1} more"
        elif loops["waiting_confirmation"]:
            current = "Waiting for a confirmation"
        elif loops["open_loops"]:
            n = loops["open_loops"]
            current = f"Carrying {n} open loop{'s' if n != 1 else ''}"
    model = ((health or {}).get("llm") or {}).get("model") or ""
    # Phase 9: which role is resident ("Cortana is looking…" while vision
    # borrows the Orin) and the last swap, from sc-core health. Absent on an
    # older sc-core: plain defaults, never a guessed swap.
    swap = (health or {}).get("model_swap") or {}
    if state != "down" and swap.get("model_role") == "vision" and not current:
        current = "Cortana is looking…"
    return {
        "state": state,
        "label": _LABELS[state],
        "reason": "; ".join(reasons),
        "current_task": current,
        "open_loops": int(loops["open_loops"]),
        "downloading": downloading,
        "recently_added": loops["recently_added"],
        "ready_recent": loops["ready_recent"],
        "waiting_confirmation": int(loops["waiting_confirmation"]),
        "next_timer": loops["next_timer"],
        "model": str(model),
        "model_role": str(swap.get("model_role") or "chat"),
        "model_status": str(swap.get("model_status") or ""),
        "last_model_swap": str(swap.get("last_model_swap") or ""),
        "updated": int(now),
    }


def cortana_payload(apps_state: dict, *, health_url: str = HEALTH_URL,
                    db_path: str = DB_PATH, now: float | None = None) -> dict:
    return derive_cortana(apps_state, fetch_health(health_url),
                          read_loops(db_path, now=now), now=now)


def _env(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out


class Reporter:
    """Publishes discovery once per connection and the state when up/down changes (or every RESEND_S).

    The Cortana payload rides the same tick: republished when anything but
    its ``updated`` stamp changes (a download ticking up in percent counts),
    and at least every RESEND_S so ``updated`` stays honest.
    """

    def __init__(self, publish, apps: tuple[App, ...] | None = None, http=http_probe, unit=unit_probe,
                 cortana=None, gone: list[str] | None = None):
        self.publish, self.http, self.unit = publish, http, unit
        self.apps = listed() if apps is None else apps
        self.gone = removals() if gone is None else gone
        # cortana(apps_state, now=wall) -> payload; injectable for tests.
        self.cortana = cortana or (lambda state, now=None: cortana_payload(state, now=now))
        self._last: str | None = None
        self._last_t = 0.0
        self._last_cortana: str | None = None

    def announce(self) -> None:
        for topic in self.gone:  # Home Assistant deletes an entity whose retained config is empty
            self.publish(topic, "", True)
        for topic, payload in discovery(self.apps).items():
            self.publish(topic, json.dumps(payload), True)
        self._last = None
        self._last_cortana = None

    def tick(self, now: float | None = None) -> dict:
        now = time.monotonic() if now is None else now
        state = check(self.apps, self.http, self.unit)
        key = json.dumps({k: v["up"] for k, v in state.items() if k != "_summary"}, sort_keys=True)
        due = key != self._last or now - self._last_t >= RESEND_S
        if due:
            self.publish(STATE, json.dumps(state, sort_keys=True), True)
            self._last, self._last_t = key, now
        try:
            payload = self.cortana(state, now=time.time())
        except Exception:  # the app sensors must survive a Cortana-state bug
            log.exception("cortana state derivation failed")
            return state
        ckey = json.dumps({k: v for k, v in payload.items() if k != "updated"}, sort_keys=True)
        if ckey != self._last_cortana or due:
            self.publish(CORTANA_STATE, json.dumps(payload, sort_keys=True), True)
            self._last_cortana = ckey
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

    health_url = os.environ.get("SC_CORTANA_HEALTH_URL", HEALTH_URL)
    db_path = os.environ.get("SC_DB_PATH", DB_PATH)
    rep = Reporter(publish, cortana=lambda state, now=None: cortana_payload(
        state, health_url=health_url, db_path=db_path, now=now))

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
