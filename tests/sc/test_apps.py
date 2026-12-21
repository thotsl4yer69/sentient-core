"""sc-apps: each Orin app's up/down as Home Assistant sensors over MQTT,
plus the one truthful Cortana state sensor (Phase 8)."""

from __future__ import annotations

import http.server
import json
import threading

import pytest

from sc import apps
from sc.apps import (
    APPS,
    AVAIL,
    CORTANA_STATE,
    RETIRED,
    STATE,
    App,
    Reporter,
    check,
    derive_cortana,
    discovery,
    hidden,
    http_probe,
    listed,
    read_loops,
    removals,
)

WEB = App("web", "Web", "mdi:web", 1)
SVC = App("svc", "Svc", "mdi:cog", unit="x.service")
IDLE = App("idle", "Idle", "mdi:sleep", unit="y.service", idle_note="off on purpose")


def probes(up: dict[str, bool]):
    return (lambda a: (up[a.id], "Running" if up[a.id] else "Not answering"),
            lambda a: (up[a.id], "Running" if up[a.id] else "Stopped"))


def test_ids_unique_and_entities_named():
    ids = [a.id for a in APPS]
    assert len(ids) == len(set(ids))
    disc = discovery()
    assert len(disc) == len(APPS) + 2
    names = {p["default_entity_id"] for p in disc.values()}
    assert "binary_sensor.orin_app_iptv" in names and "sensor.orin_apps_up" in names
    assert "sensor.cortana_status" in names
    assert not set(RETIRED) & set(ids)
    for p in disc.values():
        assert p["availability"] == [{"topic": AVAIL}]
        assert p["state_topic"] in (STATE, CORTANA_STATE)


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
    assert attrs["detail"] == "Running"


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
    fake = lambda state, now=None: {"state": "ready", "updated": 1}
    rep = Reporter(lambda t, p, r: sent.append((t, p)), (WEB, SVC, IDLE), http, unit,
                   cortana=fake, gone=[])
    rep.announce()
    assert len(sent) == 5
    sent.clear()
    rep.tick(now=1000)
    rep.tick(now=1030)
    assert [t for t, _ in sent] == [STATE, CORTANA_STATE]
    up["svc"] = False
    rep.tick(now=1060)
    assert len(sent) == 4 and json.loads(sent[-2][1])["svc"]["up"] is False
    rep.tick(now=1060 + apps.RESEND_S)
    assert len(sent) == 6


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
    assert ok is up and detail == ("Running" if up else "Not answering")


def test_http_probe_nothing_listening():
    ok, detail = http_probe(App("t", "T", "mdi:x", 1))
    assert not ok and detail == "Not answering"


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


# ── Phase 8: one truthful Cortana state ──────────────────────────────────

NOW = 1_800_000_000.0
HEALTH_OK = {"status": "ok", "llm": {"ok": True, "model": "qwen3-4b"}, "db": "ok",
             "active_turn": None, "queued": 0}
LOOPS_EMPTY = {"downloading": [], "recently_added": [], "ready_recent": [],
               "waiting_confirmation": 0, "open_loops": 0, "next_timer": None}


def brain_state(up=True):
    return {"brain": {"up": up}, "llm": {"up": up}}


def test_cortana_ready_with_current_task_from_download():
    loops = dict(LOOPS_EMPTY, open_loops=2, downloading=[
        {"title": "Dune: Part Two (2024)", "kind": "movie",
         "state": "downloading", "progress_pct": 42}])
    p = derive_cortana(brain_state(), HEALTH_OK, loops, now=NOW)
    assert p["state"] == "ready" and p["label"] == "Ready" and p["reason"] == ""
    assert p["current_task"] == "Downloading Dune: Part Two (2024) (42%)"
    assert p["open_loops"] == 2 and p["model"] == "qwen3-4b"
    assert p["downloading"][0]["title"].startswith("Dune")


def test_cortana_active_turn_outranks_download_as_current_task():
    health = dict(HEALTH_OK, active_turn={"id": "t1", "kind": "voice"})
    loops = dict(LOOPS_EMPTY, downloading=[
        {"title": "Heat (1995)", "kind": "movie", "state": "searching", "progress_pct": 0}])
    p = derive_cortana(brain_state(), health, loops, now=NOW)
    assert p["current_task"] == "Talking with someone"


def test_cortana_down_when_not_running_and_not_answering():
    loops = dict(LOOPS_EMPTY, open_loops=1, downloading=[
        {"title": "Heat (1995)", "kind": "movie", "state": "downloading", "progress_pct": 10}])
    p = derive_cortana(brain_state(up=False), None, loops, now=NOW)
    assert p["state"] == "down" and p["label"] == "Down"
    assert p["current_task"] == ""  # last-known work is not live work


def test_cortana_degraded_running_but_not_answering():
    p = derive_cortana(brain_state(up=True), None, LOOPS_EMPTY, now=NOW)
    assert p["state"] == "degraded" and "not answering" in p["reason"]


def test_cortana_degraded_model_or_memory_and_unreadable_tasks():
    health = {"status": "degraded", "llm": {"ok": False, "model": None}, "db": "ok"}
    p = derive_cortana(brain_state(), health, LOOPS_EMPTY, now=NOW)
    assert p["state"] == "degraded" and "model" in p["reason"]
    health = {"status": "degraded", "llm": {"ok": True}, "db": "corrupt"}
    p = derive_cortana(brain_state(), health, None, now=NOW)
    assert p["state"] == "degraded"
    assert "memory" in p["reason"] and "task list" in p["reason"]
    # Healthy core + unreadable task tables is degraded, never a guessed ready.
    p = derive_cortana(brain_state(), HEALTH_OK, None, now=NOW)
    assert p["state"] == "degraded" and p["downloading"] == []


def test_cortana_health_ok_outranks_disagreeing_unit_probe():
    # Brain started by hand / model served elsewhere: a healthy answer is
    # the stronger evidence, so the one sensor does not contradict itself.
    p = derive_cortana(brain_state(up=False), HEALTH_OK, LOOPS_EMPTY, now=NOW)
    assert p["state"] == "ready"


def test_cortana_payload_has_no_http_jargon():
    for health, loops, up in ((HEALTH_OK, LOOPS_EMPTY, True), (None, None, False),
                              ({"status": "degraded", "llm": {"ok": False}}, None, True)):
        blob = json.dumps(derive_cortana(brain_state(up), health, loops, now=NOW))
        assert "HTTP" not in blob and ".service" not in blob and "503" not in blob


def test_app_states_are_plain_words():
    http, unit = probes({"web": True, "svc": False, "idle": False})
    state = check((WEB, SVC, IDLE), http, unit)
    assert state["web"]["state"] == "Running"
    assert state["svc"]["state"] == "Stopped"
    assert state["idle"]["state"] == "Off on purpose"
    assert "HTTP" not in json.dumps(state)


def test_read_loops_from_task_tables(tmp_path):
    import sqlite3
    db_path = tmp_path / "sc.db"
    db = sqlite3.connect(db_path)
    db.executescript("""
        CREATE TABLE request_watches (id INTEGER PRIMARY KEY, owner TEXT, kind TEXT,
            arr_id INTEGER, title TEXT, year INTEGER, state TEXT, progress REAL,
            notified REAL, created REAL);
        CREATE TABLE pending_actions (id INTEGER PRIMARY KEY, person TEXT, task TEXT,
            prompt TEXT, expires REAL, resolved REAL);
        CREATE TABLE open_loops_store (id INTEGER PRIMARY KEY, kind TEXT, person TEXT,
            text TEXT, state TEXT);
        CREATE TABLE timers (id INTEGER PRIMARY KEY, owner TEXT, label TEXT, due REAL,
            fired REAL, cancelled REAL);
    """)
    db.execute("INSERT INTO request_watches VALUES (1,'jack','movie',7,'Dune: Part Two',"
               "2024,'downloading',0.42,NULL,?)", (NOW - 60,))
    db.execute("INSERT INTO request_watches VALUES (2,'jack','movie',8,'Heat',1995,"
               "'ready',1.0,?,?)", (NOW - 3600, NOW - 7200))
    db.execute("INSERT INTO pending_actions VALUES (1,'jack','request_confirm','Add it?',"
               "?,NULL)", (NOW + 300,))
    db.execute("INSERT INTO open_loops_store VALUES (1,'download','jack','Dune','open')")
    db.execute("INSERT INTO open_loops_store VALUES (2,'promise','jack','Plumber','open')")
    db.execute("INSERT INTO timers VALUES (1,'jack','Bins',?,NULL,NULL)", (NOW + 3600,))
    db.commit(); db.close()
    loops = read_loops(str(db_path), now=NOW)
    assert loops["downloading"] == [{"title": "Dune: Part Two (2024)", "kind": "movie",
                                     "state": "downloading", "progress_pct": 42}]
    assert loops["recently_added"][0]["title"] == "Heat (1995)"
    assert loops["ready_recent"][0]["title"] == "Heat (1995)"
    assert loops["waiting_confirmation"] == 1
    assert loops["open_loops"] == 3  # 2 stored loops + 1 live confirmation
    assert loops["next_timer"]["label"] == "Bins"


def test_read_loops_missing_db_is_none_not_empty(tmp_path):
    assert read_loops(str(tmp_path / "nope.db"), now=NOW) is None


def test_cortana_vision_role_surfaces_as_looking():
    health = dict(HEALTH_OK, model_swap={
        "model_role": "vision", "model_status": "Cortana is looking…",
        "last_model_swap": "chat -> vision (qwen3-vl-2b)"})
    p = derive_cortana(brain_state(), health, LOOPS_EMPTY, now=NOW)
    assert p["model_role"] == "vision"
    assert p["model_status"] == "Cortana is looking…"
    assert p["last_model_swap"] == "chat -> vision (qwen3-vl-2b)"
    assert p["current_task"] == "Cortana is looking…"
    # Older sc-core without model_swap: plain defaults, no guessed swap.
    p = derive_cortana(brain_state(), HEALTH_OK, LOOPS_EMPTY, now=NOW)
    assert p["model_role"] == "chat" and p["last_model_swap"] == ""
