"""Smoke-test a model served by llama-server the way sc-core uses it.

    python tools/model_smoke.py --url http://127.0.0.1:18080 --id qwen35-4b [--report out.json]

Three checks, all with enable_thinking off (sc-core's setting):
  answer   a plain question gets a non-empty answer with no thinking text in it
  tool     "turn off the lounge light" with a light tool comes back as a tool call to that tool
  speed    tokens per second and prompt time from llama-server's own timings (reported, not judged)
Exit 0 when answer and tool pass, 1 otherwise. Used by .github/workflows/sc-models.yml (CPU runner)
and by deploy/v3/orin-models.sh bench (on the Orin's GPU).
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request

TOOLS = [{
    "type": "function",
    "function": {
        "name": "set_light",
        "description": "Turn a light in the house on or off.",
        "parameters": {
            "type": "object",
            "properties": {
                "room": {"type": "string", "description": "Room name, e.g. lounge, kitchen"},
                "state": {"type": "string", "enum": ["on", "off"]},
            },
            "required": ["room", "state"],
        },
    },
}]
THINK_MARKS = ("<think>", "</think>")


def post(url: str, body: dict, timeout: float) -> tuple[dict, float]:
    req = urllib.request.Request(url + "/v1/chat/completions", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    t0 = time.monotonic()
    with urllib.request.urlopen(req, timeout=timeout) as r:
        out = json.loads(r.read().decode())
    return out, time.monotonic() - t0


def base(messages: list[dict], max_tokens: int) -> dict:
    return {"messages": messages, "max_tokens": max_tokens, "temperature": 0, "stream": False,
            "chat_template_kwargs": {"enable_thinking": False}}


def check_answer(url: str, timeout: float) -> dict:
    body = base([{"role": "system", "content": "You are a house assistant. Answer in one short sentence."},
                 {"role": "user", "content": "What is the boiling point of water at sea level in Celsius?"}], 96)
    out, wall = post(url, body, timeout)
    msg = out["choices"][0]["message"]
    text = (msg.get("content") or "").strip()
    t = out.get("timings") or {}
    ok = bool(text) and not any(m in text for m in THINK_MARKS) and "100" in text
    return {"ok": ok, "text": text[:200], "wall_s": round(wall, 2),
            "tok_s": round(float(t.get("predicted_per_second") or 0), 2),
            "prompt_ms": round(float(t.get("prompt_ms") or 0), 1),
            "tokens": int(t.get("predicted_n") or 0)}


def check_tool(url: str, timeout: float) -> dict:
    body = base([{"role": "system", "content": "You control the house with tools. Use a tool when asked to change something."},
                 {"role": "user", "content": "Turn off the lounge light."}], 256)
    body["tools"] = TOOLS
    out, wall = post(url, body, timeout)
    calls = out["choices"][0]["message"].get("tool_calls") or []
    got = []
    for c in calls:
        fn = c.get("function") or {}
        try:
            args = json.loads(fn.get("arguments") or "{}")
        except ValueError:
            args = {}
        got.append({"name": fn.get("name"), "args": args})
    ok = any(g["name"] == "set_light" and str(g["args"].get("state", "")).lower() == "off"
             and "lounge" in str(g["args"].get("room", "")).lower() for g in got)
    return {"ok": ok, "calls": got, "wall_s": round(wall, 2)}


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--url", default="http://127.0.0.1:18080")
    p.add_argument("--id", default="model")
    p.add_argument("--timeout", type=float, default=600)
    p.add_argument("--report")
    a = p.parse_args()
    url = a.url.rstrip("/")
    result: dict = {"id": a.id}
    try:
        result["answer"] = check_answer(url, a.timeout)
        result["tool"] = check_tool(url, a.timeout)
    except (urllib.error.URLError, OSError, KeyError, IndexError, ValueError) as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
    result["ok"] = bool(result.get("answer", {}).get("ok") and result.get("tool", {}).get("ok"))
    line = json.dumps(result)
    print(line)
    if a.report:
        with open(a.report, "w", encoding="utf-8") as f:
            f.write(line + "\n")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
