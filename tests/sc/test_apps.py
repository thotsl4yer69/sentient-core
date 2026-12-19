"""sc-apps: each Orin app's up/down as Home Assistant sensors over MQTT."""

from __future__ import annotations

import http.server
import json
import threading

import pytest

from sc import apps
from sc.apps import APPS, AVAIL, RETIRED, STATE, App, Reporter, check, discovery, hidden, http_probe, listed, removals

WEB = App("web", "Web", "mdi:web", 1)
SVC = App("svc", "Svc", "mdi:cog", unit="x.service")
IDLE = App("idle", "Idle", "mdi:sleep", unit="y.service", idle_note="off on purpose")


def probes(up: dict[str, bool]):
    return (lambda a: (up[a.id], "HTTP 200 in 3 ms" if up[a.id] else "No answer"),
            lambda a: (up[a.id], "active" if up[a.id] else "inactive"))


def test_ids_unique_and_entities_named():
    ids = [a.id for a in APPS]
    assert len(ids) == len(set(ids))
    disc = discovery()
    assert len(disc) == len(APPS) + 1
    names = {p["default_entity_id"] for p in disc.values()}
    assert "binary_sensor.orin_app_iptv" in names and "sensor.orin_apps_up" in names
    assert not set(RETIRED) & set(ids)
    for p in disc.values():
        assert p["availability"] == [{"topic": AVAIL}] and p["state_topic"] == STATE


def test_templates_read_the_state_message():
    """The value templates HA will run, rendered against a real check() result."""
    jinja2 = pytest.importorskip("jinja2")  # HA's template engine; not a dependency of sc
    http, unit = probes({"web": True, "svc": False, "idle": False})
    state = check((WEB, SVC, IDLE), http, unit)
    env = jinja2.Environment()
    env.filters["tojson"] = json.dumps
    disc = discovery((WEB, SVC, IDLE))

    def render(tpl: str) -> str:
        return env.from_string(tpl).render(value_json=state)

    on = {k.split("/")[3]: render(p["value_template"]) for k, p in disc.items() if "binary_sensor" in k}
    assert on == {"app_web": "ON", "app_svc": "OFF", "app_idle": "OFF"}
    summary = next(p for k, p in disc.items() if k.endswith("apps_up/config"))
    assert render(summary["value_template"]) == "1 of 2 up"
    attrs = json.loads(render(disc["homeassistant/binary_sensor/sc_orin/app_web/config"]["json_attributes_template"]))
    assert attrs["detail"] == "HTTP 200 in 3 ms"


def test_expected_idle_is_not_counted_as_down():
    http, unit = probes({"web": True, "svc": True, "idle": False})
    s = check((WEB, SVC, IDLE), http, unit)["_summary"]
    assert s == {"up": 2, "total": 2, "down": [], "text": "2 of 2 up"}
    http, unit = probes({"web": False, "svc": True, "idle": True})
    s = check((WEB, SVC, IDLE), http, unit)["_summary"]
    assert s["down"] == ["Web"] and s["text"] == "2 of 3 up"


def test_publishes_on_change_only_then_resends():
    sent: list[tuple[str, str]] = []
    up = {"web": True, "svc": True, "idle": False}
    http, unit = probes(up)
    rep = Reporter(lambda t, p, r: sent.append((t, p)), (WEB, SVC, IDLE), http, unit, gone=[])
    rep.announce()
    assert len(sent) == 4
    sent.clear()
    rep.tick(now=1000)
    rep.tick(now=1030)
    assert [t for t, _ in sent] == [STATE]
    up["svc"] = False
    rep.tick(now=1060)
    assert len(sent) == 2 and json.loads(sent[-1][1])["svc"]["up"] is False
    rep.tick(now=1060 + apps.RESEND_S)
    assert len(sent) == 3


@pytest.fixture
def server():
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            code = {"/ok": 200, "/login": 302, "/auth": 401, "/boom": 503}[self.path]
            self.send_response(code)
            if code == 302:
                self.send_header("Location", "/elsewhere")
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1]
    srv.shutdown()


@pytest.mark.parametrize(("path", "up"), [("/ok", True), ("/login", True), ("/auth", True), ("/boom", False)])
def test_http_probe_real_server(server, path, up):
    ok, detail = http_probe(App("t", "T", "mdi:x", server, path))
    assert ok is up and detail.startswith("HTTP ")


def test_http_probe_nothing_listening():
    ok, detail = http_probe(App("t", "T", "mdi:x", 1))
    assert not ok and detail.startswith("No answer on :1")


def test_retired_and_moved_apps_are_removed_from_home_assistant(tmp_path):
    hide = tmp_path / "apps.hide"
    hide.write_text("# moved to the ATHENA PC\nsonarr\nradarr  # with Jellyfin\n\nnot_an_app\n")
    assert hidden(hide) == {"sonarr", "radarr", "not_an_app"}
    assert hidden(tmp_path / "missing") == frozenset()
    gone = hidden(hide)
    assert {a.id for a in listed(hide=gone)} == {a.id for a in APPS} - {"sonarr", "radarr"}
    topics = removals(hide=gone)
    assert "homeassistant/binary_sensor/sc_orin/app_sonarr/config" in topics
    assert "homeassistant/binary_sensor/sc_orin/app_gods_eye/config" in topics  # retired
    assert not any("not_an_app" in t for t in topics)  # only ids sc-apps ever announced
    sent: list[tuple[str, str]] = []
    rep = Reporter(lambda t, p, r: sent.append((t, p)), listed(hide=gone), *probes({}), gone=topics)
    rep.announce()
    cleared = [t for t, p in sent if p == ""]
    assert cleared == topics and sent[: len(topics)] == [(t, "") for t in topics]  # cleared before announcing


def test_waiting_for_hardware_is_expected_idle_not_down():
    by_id = {a.id: a for a in APPS}
    assert by_id["voice"].idle_note and by_id["sdr"].idle_note
