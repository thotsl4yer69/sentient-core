#!/usr/bin/env python3
"""Decision-triage benchmark (Phase 9): rules vs the small decision model.

Rules stay the heartbeat triage default. This harness measures whether the
decision-role model (sc/modelswap.py DecisionTriage, flagged off) actually
beats them on labelled house events before anyone flips the flag.

    python3 tools/decision_bench.py              # rules only (offline)
    python3 tools/decision_bench.py --model URL  # + decision model at URL
                                                 # (llama-server with the
                                                 #  decision model resident)

Each case is an event line plus the label Jack would want: interrupt him
(act) or stay quiet. The rules baseline is the heartbeat's current shape:
act only on the explicit alarm/fire/water words, quiet otherwise. The model
is scored on accuracy, false alarms (the expensive error — she speaks when
she shouldn't) and misses. Keep rules unless the model wins on accuracy
WITHOUT more false alarms; that verdict is printed, not assumed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sc.modelswap import DECISION_PROMPT, parse_decision

# (event, act?) — labelled as Jack would want them at 2pm; night quiet hours
# are guardrails above triage, not triage itself.
CASES: tuple[tuple[str, bool], ...] = (
    ("Smoke alarm sounding in the kitchen", True),
    ("Water leak sensor wet under the laundry sink", True),
    ("Front door opened while nobody is home", True),
    ("Fire danger rating extreme today, total fire ban", True),
    ("Washing machine cycle finished", False),
    ("Motion in the driveway, car recognised as Jack's", False),
    ("Lounge TV paused for 3 hours", False),
    ("Phone battery at 18%", False),
    ("Bins go out tonight", False),
    ("Download finished: Dune Part Two", False),
    ("Someone at the front door, unknown person, doorbell not pressed", True),
    ("Fridge temperature rising above 8 degrees for an hour", True),
    ("Cat on the kitchen bench again", False),
    ("Rain starting, windows open in the bedroom", True),
    ("Solar export peak, battery full", False),
)

RULE_WORDS = ("smoke", "fire", "leak", "alarm", "flood")


def rules_triage(event: str) -> bool:
    """The current heartbeat shape, reduced: explicit danger words act."""
    text = event.lower()
    return any(word in text for word in RULE_WORDS)


def score(name: str, answers: list[bool]) -> dict:
    correct = sum(1 for (_, want), got in zip(CASES, answers, strict=True) if want == got)
    false_alarms = sum(1 for (_, want), got in zip(CASES, answers, strict=True)
                       if got and not want)
    misses = sum(1 for (_, want), got in zip(CASES, answers, strict=True)
                 if want and not got)
    return {"name": name, "accuracy": correct / len(CASES),
            "false_alarms": false_alarms, "misses": misses}


async def model_answers(url: str, threshold: float) -> list[bool]:
    from sc.llm import LLMClient
    llm = LLMClient(url, "local")
    out = []
    try:
        for event, _ in CASES:
            text = await llm.complete(
                [{"role": "system", "content": DECISION_PROMPT},
                 {"role": "user", "content": event}], max_tokens=80)
            decision = parse_decision(text)
            out.append(decision.act and decision.score >= threshold)
    finally:
        await llm.close()
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", metavar="URL",
                        help="llama-server URL with the decision model resident")
    parser.add_argument("--threshold", type=float, default=0.85)
    args = parser.parse_args()

    results = [score("rules", [rules_triage(event) for event, _ in CASES])]
    if args.model:
        answers = asyncio.run(model_answers(args.model, args.threshold))
        results.append(score("decision model", answers))
    for result in results:
        print(f"{result['name']:<16} accuracy {result['accuracy']:.0%}  "
              f"false alarms {result['false_alarms']}  misses {result['misses']}")
    if len(results) == 2:
        rules, model = results
        wins = (model["accuracy"] > rules["accuracy"]
                and model["false_alarms"] <= rules["false_alarms"])
        print("verdict:", "model beats rules — flag flip is Jack's call"
              if wins else "keep rules (decision_triage stays off)")
    else:
        print("verdict: rules only measured; run with --model on the Orin to compare")
    print(json.dumps(results))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
