"""The self-model loop (Phase 7): act -> record -> learn.

Every path that does something (or refuses to) writes one row to the actions
log in sc/workspace.py, so "what have you done today?", "why did you do
that?" and "what are you working on?" are answered from a record, never from
the model's memory of itself. This module is the shared plumbing:

* ``log_action`` — the one safe writer. Recording must never break the
  action, and test/unknown-origin turns write nothing (Phase 5 sealing).
* ``earlier_today_block`` — the compact prompt block, owner-alone turns only
  (the caller checks), trimmed early by sc/context.py.
* ``working_on_note`` — "what are you working on?" from the open loops
  (downloads with progress, timers due, pending confirmations, promises).
* ``action_summary`` / ``correction_evidence`` — what nightly reflection and
  lesson extraction see: outcomes alongside corrections, so a lesson can
  cite the action record it came from.

Actor values (the ``actor`` column): ``rule`` (a rules-parser command turn
in sc/brain.py, incl. media and download confirm resolutions), ``decide``
and ``heartbeat`` (sc/agency.py, Phase 4), ``tool`` (a typed tool execution,
sc/tools.py), ``task`` (a registry task outcome, sc/tasks.py — speak,
request_media, scenes, shopping, bins, Tapline), ``job`` (a background job
outcome, sc/jobs.py), ``watcher`` (a download watch reaching its terminal
state, sc/requests.py) and ``clock`` (a timer ringing, sc/jobs.py — the one
extension past the plan's list; a timer ring is something she did, and
calling it a job would blur the research lane). One execution writes one
row: a task run through a tool is logged by the registry as ``task``, not
again as ``tool``; a speak/request command turn is logged by the registry,
not again by the brain. Failures and refusals are rows too — a refusal she
can't point to is a refusal she'll misremember as a success.

Privacy is the actions rule everywhere: the owner sees every action, anyone
else only actions that were for them (sc/workspace.py:recent_actions), and
the open-loops answer applies the same filter per loop.
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from datetime import datetime
from zoneinfo import ZoneInfo

from sc.memory_gate import accept

logger = logging.getLogger("sc.selfmodel")

ACTORS = ("rule", "decide", "heartbeat", "tool", "task", "job", "watcher", "clock")

# Read-only tool executions are recorded (the log is complete) but they are
# not "things she did today" worth prompt tokens or reflection lines.
_QUIET_TASKS = frozenset({"clock", "calc", "convert", "house_state", "recall", "lookup",
                          "summary", "skill", "index"})
_FAILURE = re.compile(r"\b(NOT|didn't|couldn't|failed|refused|nothing was|no answer|"
                      r"isn't set up|switched off|expired|cancelled)\b", re.IGNORECASE)


def log_action(work, *, actor: str, person: str = "", intent: str = "", task: str = "",
               entity: str = "", result: str = "", why: str = "",
               notice_id: str | None = None, now: float | None = None,
               origin: str = "owner", settings=None) -> None:
    """Write one actions row, or quietly not: no workspace, a test/unknown
    origin, or a database error must never cost the action or the reply."""
    if work is None or not accept(origin):
        return
    retention = float(getattr(settings, "actions_retention_days", 90) or 90)
    try:
        work.log_action(actor=actor, person=(person or "").lower(), intent=intent, task=task,
                        entity=entity, result=result, why=why, notice_id=notice_id, now=now,
                        retention_days=retention)
    except TypeError:
        # A workspace from before the retention knob (tests' fakes).
        try:
            work.log_action(actor=actor, person=(person or "").lower(), intent=intent,
                            task=task, entity=entity, result=result, why=why,
                            notice_id=notice_id, now=now)
        except Exception:
            logger.exception("actions log write failed")
    except Exception:
        logger.exception("actions log write failed")


def consequential(row) -> bool:
    """Worth the earlier-today block / a reflection line: not a read-only
    lookup, and (for background housekeeping jobs) only research counts."""
    task = (getattr(row, "task", "") or "").split(":")[0]
    if getattr(row, "actor", "") == "job" and task != "research":
        return False
    return task not in _QUIET_TASKS


def _when(ts: float, tz: ZoneInfo) -> str:
    return datetime.fromtimestamp(ts, tz).strftime("%-I:%M %p")


def earlier_today_block(work, *, owner: str, tz: ZoneInfo, now: float,
                        limit: int = 5) -> str | None:
    """The compact "earlier today you…" block. Owner-alone turns only — the
    caller (sc/brain.py) checks the audience, because the owner sees every
    action and nobody else may. Trimmed early (sc/context.py ranks it first
    to drop): continuity is nice, the current turn matters more."""
    if work is None or not owner:
        return None
    local = datetime.fromtimestamp(now, tz)
    since = local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    try:
        rows = work.recent_actions(person=owner, owner=owner, limit=25, since=since)
    except Exception:
        logger.exception("earlier-today read failed")
        return None
    rows = [r for r in rows if consequential(r)][:limit]
    if not rows:
        return None
    lines = [f"- {_when(r.ts, tz)} ({r.actor}): {r.result or r.task}" for r in reversed(rows)]
    return ("## Earlier today you did these things (from your actions log; "
            "mention only if it fits, never invent more)\n" + "\n".join(lines))


# ── "what are you working on?" ───────────────────────────────────────────

_WORKING_ON = re.compile(
    r"^\s*(?:hey[, ]+|cortana[, ]+)?(?:"
    r"what (?:are you|have you been) (?:working on|up to|doing)(?: right now| at the moment)?"
    r"|what'?s (?:still )?(?:running|downloading|in flight|pending|open)"
    r"|anything (?:still )?(?:running|downloading|pending|in flight|open)"
    r"|are you (?:still )?(?:working on|downloading) (?:anything|something)"
    r")\s*\??\s*$",
    re.IGNORECASE,
)


def wants_working_on(text: str) -> bool:
    return bool(_WORKING_ON.match(text.strip()))


def working_on_note(work, person: str, *, owner: str, tz: ZoneInfo, now: float) -> str | None:
    """The open-loops answer, privacy-scoped: the owner sees every loop,
    anyone else only loops that are theirs. None when there is no workspace
    (the caller falls through); an honest "nothing" note when it is empty."""
    if work is None:
        return None
    person, owner = (person or "").lower(), (owner or "").lower()
    try:
        loops = work.open_loops(now=now)
    except Exception:
        logger.exception("open loops read failed")
        return None

    def mine(entry: dict) -> bool:
        return person == owner or str(entry.get("owner") or entry.get("person") or "").lower() == person

    lines: list[str] = []
    for d in loops.get("downloads", []):
        if d.get("finished") or not mine(d):
            continue
        title = d["title"] + (f" ({d['year']})" if d.get("year") else "")
        pct = round(100 * float(d.get("progress") or 0))
        lines.append(f"- Downloading {title}: {d['state']}, {pct}% there; "
                     f"you'll announce it in the {d.get('room') or 'lounge'} when it's ready.")
    for c in loops.get("confirms", []):
        if mine(c):
            lines.append(f"- Waiting on a confirmation from {c['person'].capitalize()}: "
                         f"{c['prompt']}")
    for t in loops.get("timers", []):
        if mine(t):
            due = datetime.fromtimestamp(t["due"], tz).strftime("%A %-I:%M %p")
            overdue = " (overdue)" if t["due"] <= now else ""
            lines.append(f"- Timer/reminder for {t['owner'].capitalize()}: {t['label']}, "
                         f"due {due}{overdue}.")
    for p in loops.get("promises", []):
        if not mine(p):
            continue
        due = (f", due {datetime.fromtimestamp(p['due'], tz).strftime('%A %-I:%M %p')}"
               if p.get("due") else "")
        overdue = " (overdue)" if p.get("due") and p["due"] <= now else ""
        lines.append(f"- Follow-up you promised {p['person'].capitalize()}: {p['text']}{due}{overdue}.")
    for r in loops.get("research", []):
        if r.get("status") == "queued" and mine(r):
            lines.append(f"- Background research for {r['owner'].capitalize()}: {r['task']}.")
    if not lines:
        return ("From your open loops: nothing is running, downloading, waiting on a "
                "confirmation or promised right now. Say so plainly; don't invent work.")
    return ("From your open loops (answer from this record only, in your own words):\n"
            + "\n".join(lines[:10]))


# ── explicit promises: "remind me about X" / "follow up on X" ─────────────
# Only the untimed forms: "remind me to ring Mum at 6" is a timer and belongs
# to the harness timer tool, which actually rings. An untimed promise is an
# open loop due tomorrow, surfaced by the heartbeat and "what are you
# working on?" until it is closed.

_FOLLOW_UP = re.compile(
    r"^\s*(?:hey[, ]+|cortana[, ]+)?(?:please\s+)?"
    r"(?:remind me (?:about|to follow up on)|follow up (?:on|about|with)?|"
    r"don'?t let me forget(?: about)?|keep an eye on)\s+(.+?)[\s.!]*$",
    re.IGNORECASE,
)
_TIMED = re.compile(
    r"\b(?:at \d|in \d|tomorrow|tonight|today|next \w+day|on \w+day|"
    r"\d+\s*(?:minutes?|mins?|hours?|hrs?|days?|am|pm)|o'?clock|am\b|pm\b)\b",
    re.IGNORECASE,
)


def parse_follow_up(text: str) -> str | None:
    """The thing to follow up on, or None. Timed reminders return None so the
    timer path keeps them; questions never promise anything."""
    if text.strip().endswith("?"):
        return None
    m = _FOLLOW_UP.match(text.strip())
    if not m or _TIMED.search(text):
        return None
    what = " ".join(m.group(1).split())[:200].strip(" .")
    return what if len(what) >= 3 else None


# ── reflection / lesson evidence ──────────────────────────────────────────

def action_summary(rows, *, tz: ZoneInfo, limit: int = 8) -> str:
    """One compact block for the nightly reflection prompt: counts by actor,
    then the consequential outcomes (failures first — those are the ones a
    self-note might change). Bounded, so action noise can't crowd out the
    day's conversation or talk the guard into more changed lines."""
    rows = [r for r in rows if consequential(r)]
    if not rows:
        return ""
    counts = Counter(r.actor for r in rows)
    head = "Your recorded actions today: " + ", ".join(
        f"{n} via {actor}" for actor, n in sorted(counts.items())) + "."
    failed = [r for r in rows if _FAILURE.search(r.result or "")]
    rest = [r for r in rows if r not in failed]
    lines = [f"- {_when(r.ts, tz)} ({r.actor}) {r.result or r.task}"
             + (f" [reason: {r.why}]" if r.why else "")
             for r in (failed + rest)[:limit]]
    return head + "\n" + "\n".join(lines)


_WORD = re.compile(r"[a-z]{3,}")
_STOP = frozenset({"the", "and", "you", "that", "this", "with", "don't", "dont", "not",
                   "please", "just", "when", "what", "your", "yours", "instead", "rather"})


def _words(text: str) -> set[str]:
    return {w for w in _WORD.findall((text or "").lower()) if w not in _STOP}


def correction_evidence(rows, correction: str, before: str = "") -> str | None:
    """The action record a correction is about, as one citable line, or None.

    A correction like "pause, don't turn off" right after a heartbeat turned
    the TV off should become a lesson that cites that record — evidence, not
    vibes. Matching is deliberately plain: shared content words between the
    correction (plus what she said just before) and the row's task/entity/
    result/intent; the newest best match wins, and a weak match cites
    nothing rather than the wrong action."""
    want = _words(correction) | _words(before)
    if not want:
        return None
    best, best_score = None, 0
    for row in rows:  # newest first, as recent_actions returns them
        have = _words(" ".join((row.task or "", row.entity or "", row.result or "",
                                row.intent or "")))
        score = len(want & have)
        if score > best_score:
            best, best_score = row, score
    if best is None or best_score < 2:
        return None
    return (f"Recorded action it corrects (#{best.id}, via {best.actor}): "
            f"{best.result or best.task}"
            + (f" Reason recorded then: {best.why}." if best.why else ""))
