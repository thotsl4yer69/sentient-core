"""sc-oracle: the crystal ball's requests, answers from sc-core, and the fallback."""

from __future__ import annotations

import json

import pytest

from sc.oracle import ANSWER, STATE, Oracle, discovery, parse_request, prompt


@pytest.mark.parametrize("topic, payload, mode, question, seeker", [
    ("orin/oracle/ask", b'{"id":"b1","mode":"fortune","seeker":"Jack"}', "fortune", "", "Jack"),
    ("orin/oracle/ask", b'{"id":"b2","question":"Will it rain tomorrow?"}', "answer", "Will it rain tomorrow?", ""),
    ("orin/oracle/ask", b'{"id":"b3","mode":"yesno","text":"Should I buy the car?"}', "yesno", "Should I buy the car?", ""),
    ("orin/oracle/request", b"Will the Tigers win?", "answer", "Will the Tigers win?", ""),
    ("orin/oracle/tap", b"", "fortune", "", ""),
    ("orin/oracle/tap", b"fortune", "fortune", "", ""),
    ("orin/oracle/ask", b'{"mode":"answer"}', "fortune", "", ""),  # no question: a fortune
])
def test_requests(topic, payload, mode, question, seeker):
    req = parse_request(topic, payload)
    assert (req.mode, req.question, req.seeker) == (mode, question, seeker)
    assert req.id


def test_own_topics_are_never_requests():
    for last in ("state", "answer", "status"):
        assert parse_request(f"orin/oracle/{last}", b'{"id":"x"}') is None


def test_prompt_carries_the_question_and_name():
    req = parse_request("orin/oracle/ask", b'{"id":"b","question":"Is today lucky?","seeker":"Mia"}')
    msgs = prompt(req)
    assert msgs[0]["role"] == "system" and "crystal ball" in msgs[0]["content"]
    assert "Is today lucky?" in msgs[1]["content"] and "Mia" in msgs[1]["content"]


class Bus:
    def __init__(self):
        self.out, self.handlers = [], {}

    def subscribe(self, topic, handler, retained=True):
        self.handlers[topic] = (handler, retained)

    def publish(self, topic, payload, retain=False, qos=1):
        self.out.append((topic, json.loads(payload) if payload.startswith("{") else payload, retain))
        return True


class Core:
    def __init__(self, reply=None, fail=False):
        self.reply, self.fail, self.asked = reply, fail, []

    def ask(self, messages):
        self.asked.append(messages)
        if self.fail:
            raise TimeoutError("sc-core busy")
        return self.reply


def test_answer_from_sc_core_keeps_the_old_protocol():
    bus = Bus()
    oracle = Oracle(bus, Core({"text": "The **stars** lean your way 🌟.", "reveal": "yes"}), model=lambda: "g.gguf")
    assert bus.handlers["orin/oracle/#"][1] is False  # retained requests are ignored
    oracle.on_request("orin/oracle/ask", b'{"id":"b9","question":"Will it be sunny?","seeker":"Jack"}')
    oracle.on_request("orin/oracle/ask", b'{"id":"b9","question":"Will it be sunny?","seeker":"Jack"}')  # repeat
    assert oracle.queue.qsize() == 1
    answer = oracle.answer(oracle.queue.get())
    assert answer["text"] == "The stars lean your way ." and answer["reveal"] == "YES"
    assert answer["source"] == "llm" and answer["model"] == "g.gguf" and answer["id"] == "b9"
    topics = [(t, (p["state"] if t == STATE else None), r) for t, p, r in bus.out]
    assert topics == [(STATE, "thinking", True), (ANSWER, None, True), (STATE, "idle", True)]
    assert set(answer) == {"id", "mode", "seeker", "text", "reveal", "source", "ms", "model", "origin", "ts"}


def test_the_ball_always_gets_an_answer():
    bus = Bus()
    oracle = Oracle(bus, Core(fail=True))
    oracle.on_request("orin/oracle/ask", b'{"id":"f1"}')
    answer = oracle.answer(oracle.queue.get())
    assert answer["source"] == "fallback" and answer["text"] and answer["reveal"] and answer["model"] == ""


def test_discovery_matches_home_assistants_existing_device():
    cfg = discovery()
    assert {c["unique_id"] for c in cfg.values()} == {
        "orin_ai_oracle_engine_online", "orin_ai_oracle_last_answer", "orin_ai_oracle_response_ms"}
    assert all(c["device"]["identifiers"] == ["orin_ai_oracle_engine"] for c in cfg.values())
