"""tools/sc_acceptance.py: the parts that run without a live Orin.

Regressions from the first nano-desktop install (2026-12-12):
- `resources` crashed with "TypeError: can't concat NoneType to bytes" because it
  read tegrastats through a non-blocking text-mode pipe.
- `memory --verify` always asked a second person ("partner"), which a
  single-person install does not have.
"""
import importlib.util
import json
import os
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

TOOL = Path(__file__).resolve().parents[2] / "tools" / "sc_acceptance.py"


@pytest.fixture()
def acc():
    spec = importlib.util.spec_from_file_location("sc_acceptance", TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def nonblocking_pipe():
    r, w = os.pipe()
    os.set_blocking(r, False)
    return r, w


def test_read_available_lines_on_an_empty_pipe_returns_nothing(acc):
    r, w = nonblocking_pipe()
    try:
        assert acc.read_available_lines(r, b"") == ([], b"")
    finally:
        os.close(r)
        os.close(w)


def test_read_available_lines_keeps_the_unfinished_tail(acc):
    r, w = nonblocking_pipe()
    try:
        os.write(w, b"RAM 4850/7620MB cpu@57.1C\nRAM 49")
        lines, pending = acc.read_available_lines(r, b"")
        assert lines == ["RAM 4850/7620MB cpu@57.1C"]
        assert pending == b"RAM 49"
        os.write(w, b"00/7620MB tj@58C\n")
        lines, pending = acc.read_available_lines(r, pending)
        assert lines == ["RAM 4900/7620MB tj@58C"]
        assert pending == b""
    finally:
        os.close(r)
        os.close(w)


def test_read_available_lines_at_end_of_stream(acc):
    r, w = nonblocking_pipe()
    os.write(w, b"last line\n")
    os.close(w)
    try:
        assert acc.read_available_lines(r, b"") == (["last line"], b"")
    finally:
        os.close(r)


def test_has_token(acc, tmp_path, monkeypatch):
    tokens = tmp_path / "sc-tokens.txt"
    tokens.write_text("# Sentient Core tokens - created now. Give each person only their own line.\n"
                      "jack chat AAA\nvoice chat+speaker BBB\n")
    monkeypatch.setattr(acc, "TOKENS", tokens)
    assert acc.has_token("jack")
    assert acc.has_token("voice")
    assert not acc.has_token("partner")
    assert not acc.has_token("Sentient")       # the comment line is not a token
    monkeypatch.setattr(acc, "TOKENS", tmp_path / "missing.txt")
    assert not acc.has_token("jack")


def run_memory_verify(acc, tmp_path, monkeypatch, token_lines):
    tokens = tmp_path / "sc-tokens.txt"
    tokens.write_text(token_lines)
    state = tmp_path / "state.json"
    state.write_text("{}")
    monkeypatch.setattr(acc, "TOKENS", tokens)
    monkeypatch.setattr(acc, "STATE", state)
    asked = []

    def fake_chat(args, user, prompt):
        asked.append(user)
        known = " ".join(k for _, _, k in acc.FACTS)   # recalls every fact, leaks nothing
        return {"text": known if user == "jack" else "I don't know."}, 0.1, 0.2

    monkeypatch.setattr(acc, "chat", fake_chat)
    args = types.SimpleNamespace(seed=False, verify=True, user="jack", other="partner",
                                 report=str(tmp_path / "report.jsonl"))
    return acc.cmd_memory(args), asked


def test_memory_verify_single_person_skips_d2(acc, tmp_path, monkeypatch, capsys):
    passed, asked = run_memory_verify(acc, tmp_path, monkeypatch, "jack chat AAA\nvoice chat+speaker BBB\n")
    assert passed is True
    assert set(asked) == {"jack"}              # never asks as the missing person
    out = capsys.readouterr().out
    assert "SKIP D2 privacy" in out
    assert "PASS D1 recall after reboot" in out


def test_memory_verify_two_people_still_runs_d2(acc, tmp_path, monkeypatch, capsys):
    passed, asked = run_memory_verify(acc, tmp_path, monkeypatch, "jack chat AAA\npartner chat CCC\n")
    assert passed is True
    assert "partner" in asked
    assert "PASS D2 privacy" in capsys.readouterr().out


def test_memory_check_refuses_to_run_as_the_owner(acc, monkeypatch):
    """15 Dec: `memory --seed` ran as jack and Cortana took the fake dog Biscuit as real."""
    monkeypatch.setattr(acc, "cmd_memory", lambda args: pytest.fail("must not seed as the owner"))
    with pytest.raises(SystemExit, match="refusing to run 'memory' as jack"):
        acc.main(["--user", "jack", "memory", "--seed"])
    seen = []
    monkeypatch.setattr(acc, "cmd_memory", lambda args: seen.append((args.user, args.test_turns)) or True)
    assert acc.main(["--user", "jack", "--allow-owner", "memory", "--seed"]) == 0
    assert seen[-1] == ("jack", False)                            # the memory check really stores


def test_other_talking_checks_are_marked_as_tests(acc, monkeypatch):
    """The text check may run as the owner: every turn carries sc_origin=test, so sc-core keeps nothing."""
    seen = []
    monkeypatch.setattr(acc, "cmd_text", lambda args: seen.append((args.user, args.test_turns)) or True)
    assert acc.main(["--user", "jack", "text"]) == 0 and seen == [("jack", True)]
    sent = []

    class Resp:
        headers = types.MappingProxyType({"X-SC-Turn-Id": "t-1"})

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def __iter__(self):
            return iter([b'data: {"choices":[{"delta":{"content":"hi"}}]}\n', b"data: [DONE]\n"])

    monkeypatch.setattr(acc, "token", lambda user: "tok")
    monkeypatch.setattr(acc.urllib.request, "urlopen", lambda req, **kw: sent.append(req.data) or Resp())
    args = SimpleNamespace(url="http://127.0.0.1:8770", cafile=None, test_turns=True)
    out, _, _ = acc.chat(args, "jack", "hello")
    assert out["text"] == "hi" and json.loads(sent[0])["metadata"] == {"sc_origin": "test"}
