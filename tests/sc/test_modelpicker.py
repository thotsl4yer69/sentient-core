"""sc-model-picker: models.conf -> Home Assistant select, and a choice -> sc-model use."""

from __future__ import annotations

import json
import sys
import textwrap
from pathlib import Path

import pytest

from sc.modelpicker import COMMAND, STATE, STATUS, Picker, read_models

CONF = """\
# id  file  ctx  label
gemma4-e2b       gemma.gguf     4096  Gemma 4 E2B
huihui-qwen3-4b  huihui.gguf    4096  Qwen3 4B abliterated
llama32-3b       llama.gguf     4096  Llama 3.2 3B
broken           broken.gguf    4096  Fails to answer
"""


@pytest.fixture
def setup(tmp_path: Path):
    models = tmp_path / "models"
    models.mkdir()
    for f in ("gemma.gguf", "huihui.gguf", "broken.gguf"):  # llama.gguf is still downloading
        (models / f).write_bytes(b"GGUF")
    conf = tmp_path / "models.conf"
    conf.write_text(CONF)
    env = tmp_path / "llm.env"
    env.write_text("SC_LLM_IMAGE=x\nSC_LLM_MODEL_FILE=gemma.gguf\nSC_LLM_CTX=4096\n")
    calls = tmp_path / "calls"
    # Stand-in for sc-model: "use ID" rewrites llm.env like the real one; "broken" fails like it.
    fake = tmp_path / "sc_model.py"
    fake.write_text(textwrap.dedent(f"""
        import sys, re
        from pathlib import Path
        Path({str(calls)!r}).open("a").write(" ".join(sys.argv[1:]) + "\\n")
        files = {{l.split()[0]: l.split()[1] for l in Path({str(conf)!r}).read_text().splitlines()
                  if l.strip() and not l.startswith("#")}}
        want = sys.argv[2]
        if want == "broken":
            print("sc-model: broken did not come up or did not answer; putting gemma.gguf back", file=sys.stderr)
            sys.exit(1)
        env = Path({str(env)!r})
        env.write_text(re.sub(r"SC_LLM_MODEL_FILE=.*", "SC_LLM_MODEL_FILE=" + files[want], env.read_text()))
    """))
    sent: list[tuple[str, str, bool]] = []
    picker = Picker(conf, models, env, [sys.executable, str(fake)], lambda t, p, r: sent.append((t, p, r)),
                    url="http://orin:8780/")
    return picker, sent, conf, models, calls


def _last(sent, topic):
    return next(p for t, p, _ in reversed(sent) if t == topic)


def test_only_present_models_are_offered(setup, tmp_path):
    _picker, _sent, conf, models, _ = setup
    ids = [m.id for m in read_models(conf, models)]
    assert ids == ["gemma4-e2b", "huihui-qwen3-4b", "broken"]


def test_refresh_publishes_discovery_and_state_once(setup):
    picker, sent, _conf, models, _ = setup
    picker.refresh()
    select = json.loads(_last(sent, "homeassistant/select/sc_orin/model/config"))
    assert select["options"] == ["Gemma 4 E2B", "Qwen3 4B abliterated", "Fails to answer"]
    assert select["command_topic"] == COMMAND and select["state_topic"] == STATE
    assert select["default_entity_id"] == "select.orin_model"
    assert select["device"]["configuration_url"] == "http://orin:8780/"
    assert all(retain for *_, retain in sent)
    assert _last(sent, STATE) == "Gemma 4 E2B" and _last(sent, STATUS) == "Ready"
    n = len(sent)
    picker.refresh()
    assert len(sent) == n  # nothing changed, nothing sent
    (models / "llama.gguf").write_bytes(b"GGUF")  # a download finished
    picker.refresh()
    select = json.loads(_last(sent, "homeassistant/select/sc_orin/model/config"))
    assert "Llama 3.2 3B" in select["options"]


def test_choosing_a_model_switches_and_reports(setup):
    picker, sent, _conf, _models, calls = setup
    picker.refresh()
    picker.command("Qwen3 4B abliterated").join(10)
    assert calls.read_text().split("\n")[0] == "use huihui-qwen3-4b"
    statuses = [p for t, p, _ in sent if t == STATUS]
    assert "Switching to Qwen3 4B abliterated" in statuses and statuses[-1] == "Ready"
    assert _last(sent, STATE) == "Qwen3 4B abliterated"
    assert not picker.busy


def test_a_failed_switch_says_so_and_keeps_the_old_model(setup):
    picker, sent, _conf, _models, _calls = setup
    picker.refresh()
    picker.command("Fails to answer").join(10)
    assert _last(sent, STATE) == "Gemma 4 E2B"
    status = _last(sent, STATUS)
    assert status.startswith("Failed: Fails to answer.") and "putting gemma.gguf back" in status


def test_choosing_the_loaded_model_or_an_unknown_one_runs_nothing(setup):
    picker, sent, _conf, _models, calls = setup
    picker.refresh()
    n = len([1 for t, *_ in sent if t == STATE])
    assert picker.command("Gemma 4 E2B") is None
    assert len([1 for t, *_ in sent if t == STATE]) == n + 1  # state re-sent so HA shows the truth
    assert picker.command("Not a model; rm -rf /") is None
    assert picker.command("Llama 3.2 3B") is None  # listed in models.conf, but its file is missing
    assert not calls.exists()


def test_the_latest_choice_during_a_switch_runs_next(setup):
    picker, sent, _conf, _models, calls = setup
    picker.refresh()
    t = picker.command("huihui-qwen3-4b")  # ids work too
    picker.command("Fails to answer")      # queued...
    picker.command("Gemma 4 E2B")          # ...replaced by this; Gemma is not loaded by then: it runs
    t.join(20)
    assert calls.read_text().split() == ["use", "huihui-qwen3-4b", "use", "gemma4-e2b"]
    assert _last(sent, STATE) == "Gemma 4 E2B" and _last(sent, STATUS) == "Ready"


def test_athena_switches_through_the_loopback_api(setup):
    """The ATHENA screen's GET /models and POST /use: the same Picker, so HA sees the switch too."""
    import http.client
    import threading

    from sc.modelpicker import http_server

    picker, sent, *_ = setup
    picker.refresh_models_only()
    srv = http_server(picker, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def call(method, path, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
        conn.request(method, path, body=body, headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        out = resp.status, json.loads(resp.read())
        conn.close()
        return out

    code, j = call("GET", "/models")
    assert code == 200 and j["current"] == "gemma4-e2b" and not j["busy"]
    assert [m["id"] for m in j["models"]] == ["gemma4-e2b", "huihui-qwen3-4b", "broken"]
    code, j = call("POST", "/use", b'{"id": "nope"}')
    assert code == 400
    code, j = call("POST", "/use", b'{"id": "huihui-qwen3-4b"}')
    assert code == 202
    for _ in range(100):
        code, j = call("GET", "/models")
        if not j["busy"]:
            break
        threading.Event().wait(0.05)
    assert j["current"] == "huihui-qwen3-4b" and j["status"] == "Ready"
    assert _last(sent, STATE) == "Qwen3 4B abliterated"  # Home Assistant follows
    code, _ = call("GET", "/other")
    assert code == 404
    srv.shutdown()
    srv.server_close()


def test_vision_model_needs_mmproj_file_present(tmp_path):
    models = tmp_path / "models"
    models.mkdir()
    (models / "vl.gguf").write_bytes(b"GGUF")
    conf = tmp_path / "models.conf"
    conf.write_text("vl-2b vl.gguf 8192 mmproj=mmproj-vl.gguf Qwen3 VL 2B (vision)\n"
                    "chat chat.gguf 4096 Chat\n")
    (models / "chat.gguf").write_bytes(b"GGUF")
    # Encoder missing: vision model not offered, chat still is.
    assert [m.id for m in read_models(conf, models)] == ["chat"]
    (models / "mmproj-vl.gguf").write_bytes(b"GGUF")
    got = read_models(conf, models)
    assert [m.id for m in got] == ["vl-2b", "chat"]
    assert got[0].mmproj == "mmproj-vl.gguf" and got[0].label == "Qwen3 VL 2B (vision)"
    assert got[1].mmproj == ""
