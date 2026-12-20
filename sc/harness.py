"""The agent loop around the 4B model: route, act with typed tools, observe, check, then answer.

Shape (what works for a 4B model in 8 GB, taken from Hermes Agent, Claude Code style loops and smolagents,
cut down):

1. **Route** (rules, no model call). Small talk and ordinary chat skip the loop and cost nothing extra.
   Questions about the time, sums, units, the house, reminders, notes, memories, look-ups, or "look into
   it later" go to the loop.
2. **Direct** (rules, no model call). When the ask is unambiguous ("set a timer for 10 minutes",
   "what's 15% of 80", "what time is it", "5 km in miles") the tool runs straight away. Voice turns
   mostly end here, so they stay fast.
3. **Loop** (model). Each step is one grammar-constrained JSON object: a short thought, then exactly one
   tool call whose arguments are typed per tool (llama-server turns the schema into a grammar, so a
   malformed call can't happen). The code runs the tool and appends the result. The loop ends when
   the model picks ``answer`` or ``cannot``, at the step limit (4 typed, 2 spoken), on a repeated call,
   or at the time budget. A tool that crashes is retried once by the code; a failed result is shown to
   the model, which may try another way.
4. **Check** (code). Before she answers, the code writes "What you found": the results that worked,
   with sources, and for every kind of question that needed a tool but got no good result, a plain
   instruction to say she couldn't check rather than guess.
5. **Answer** (model, streamed, in her own voice, with the persona). The loop never writes the reply.

A skill that worked before for a similar ask (sc/workspace.py) is shown to the planner as a hint.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field

from sc.llm import LLMError
from sc.memory_gate import personal_question
from sc.requests import parse as parse_request
from sc.requests import wants_request
from sc.speak import wants_speak
from sc.tasks import parse_new_task, route_needs, wants_new_task
from sc.tools import (
    Tool,
    ToolContext,
    ToolResult,
    normalise_expression,
    parse_clock,
    parse_duration,
    registry,
    run_tool,
    unit,
)
from sc.turns import Turn, TurnPreempted, TurnRejected

logger = logging.getLogger("sc.harness")

OBS_CHARS = 700

# ── routing ──────────────────────────────────────────────────────────────

_ROUTES: list[tuple[str, re.Pattern]] = [
    ("task", re.compile(r"\b(remind me|reminders?|set (?:a |an )?(?:timer|alarm)|timers?|alarms?|cancel (?:the |my )?"
                        r"(?:timer|alarm|reminder)s?|(?:make|take|save|add|write) (?:a |that )?(?:down |as a )?note|"
                        r"note (?:that|this|down)|jot (?:that|this|down)|write (?:that|this|it) down|"
                        r"my notes|(?:find|read|check) (?:my |the )?notes?|what(?:'s| is| did i) (?:in )?(?:my )?notes?|"
                        r"look into|research|find out|get back to me|when you get a chance|in the background)\b", re.IGNORECASE)),
    ("time", re.compile(r"\b(what(?:'s| is) the time|what time|the date|today'?s date|what day|which day|"
                        r"how (?:many|long) (?:days|weeks|sleeps|months) (?:until|till|til|to|before|since)|"
                        r"(?:days|weeks) (?:until|till|til|to|left)|how long (?:until|till|til)|sleeps (?:until|till|til)|"
                        r"what date|day of the week|is it (?:the )?weekend|weekday)\b", re.IGNORECASE)),
    ("math", re.compile(r"(\d[\d,.]*\s*(?:[-+*/x×÷^%]|plus|minus|times|divided by|multiplied by|squared|to the "
                        r"power(?: of)?)\s*\d|\b\d+(?:\.\d+)?\s*%\s*of\b|\bsquare root\b|\bhow much is \d|\bsplit\b.*\b\d|"
                        r"\btip\b.*\d|\bconvert\b|\bhow many [a-z]+ (?:is|are|in) -?\d|\b\d+(?:\.\d+)?\s*(?:km|kms|miles?|mi|kg|kilos?|lbs?|pounds?|"
                        r"°?[cf]|celsius|fahrenheit|litres?|liters?|cups?|gallons?|feet|foot|ft|inch(?:es)?|"
                        r"metres?|meters?|cm|mm|grams?|ounces?|oz|mph|km/h|kph)\s+(?:in|to|into)\b)", re.IGNORECASE)),
    ("house", re.compile(r"\b(is (?:the |my )?[\w ]{2,30} (?:on|off|playing|paused)\b|what(?:'s| is) (?:on|playing)|"
                         r"which (?:lights?|tvs?|speakers?)|are (?:any|the) (?:lights?|tvs?)|house mode|"
                         r"anything (?:on|playing)|state of the house|what'?s happening in the house)", re.IGNORECASE)),
    ("memory", re.compile(r"\b(do you remember|how do you know|did i (?:tell|say|mention)|what did i (?:say|tell)|have i (?:told|"
                          r"mentioned)|what(?:'s| is) my (?!name\b)[a-z']+(?: [a-z']+){0,3}\s*(?:\?|$)|who is my|when is my|where (?:is|did i put) my|"
                          r"what did we (?:say|decide|talk)|last time we)(?:\b|(?<=\?)|$)", re.IGNORECASE)),
    ("lookup", re.compile(r"^(?:who (?:is|was|were)|what (?:is|are|was|were) (?:a |an |the )?(?!the time|my |your )"
                          r"|when (?:did|was|is|were)|where (?:is|was|are)|how (?:does|do|did|many|far|tall|big|"
                          r"old|long is)|why (?:is|are|do|does|did)|explain|define|tell me about|look up|"
                          r"what does .{2,40} mean)|\b(look up|wikipedia|in the (?:vault|library)|according to)\b",
                          re.IGNORECASE)),
]

_SMALL = re.compile(r"^\s*(hi|hey|hello|thanks|thank you|cheers|ok|okay|yes|no|good (morning|night)|"
                    r"how are you|what'?s up)\b[\s.!?,]*$", re.IGNORECASE)


def route(text: str) -> list[str]:
    """Kinds of question this looks like; empty means ordinary chat (no loop)."""
    t = text.strip()
    if not t or _SMALL.match(t):
        return []
    kinds = [name for name, pat in _ROUTES if pat.search(t)]
    if wants_speak(t):  # "tell the lounge ...": the speak tool, not a lookup about telling
        kinds = ["speak", *[k for k in kinds if k != "lookup"]]
    elif wants_request(t):  # "download Dune": the request tool, not a lookup about downloading
        kinds = ["request", *[k for k in kinds if k not in ("lookup", "task")]]
    elif (task_kind := wants_new_task(t)):  # shopping list / bins / Tapline (sc/tasks.py)
        kinds = [task_kind, *[k for k in kinds if k not in ("lookup", "task")]]
    # "who's my GP?", "do you know my mum's birthday?": only memory can answer the speaker's own details.
    if "memory" not in kinds and personal_question(t):
        kinds.insert(0, "memory")
    # "when is Amy's birthday": a person's own details are something she was told, not a library fact.
    if "lookup" in kinds and "memory" not in kinds and re.search(r"\b(?:[A-Z][a-z]+'s|my|our)\b", t):
        kinds.insert(kinds.index("lookup"), "memory")
    return kinds


# ── direct calls (no model) ──────────────────────────────────────────────

@dataclass
class Call:
    tool: str
    args: dict


_CONVERT = re.compile(r"(-?\d+(?:\.\d+)?)\s*([a-z°/ ]{1,20}?)\s+(?:in|to|into)\s+([a-z°/ ]{1,20}?)\s*\??$", re.IGNORECASE)
_PURE_MATH = re.compile(r"^[\d\s.,+\-*/x×÷^%()]+$")


def direct(text: str, kinds: list[str], local) -> list[Call]:
    """Calls the rules can make with certainty; [] when the model should plan."""
    t = " ".join(text.lower().split()).rstrip("?.! ")
    t = re.sub(r"^(hey |ok |okay )?(cortana[, ]+)", "", t)
    if kinds and kinds[0] in ("shopping", "bins", "tapline"):
        found = parse_new_task(text)
        if found is not None:
            return [Call(found[0], found[1])]
    if "task" in kinds:
        if re.search(r"\b(cancel|stop|delete|clear)\b.*\b(timers?|alarms?|reminders?)\b", t):
            label = re.sub(r".*\b(?:cancel|stop|delete|clear)\b\s*(?:the|my|all)?\s*", "", t)
            label = re.sub(r"\b(timers?|alarms?|reminders?)\b", "", label).strip()
            return [Call("timer", {"op": "cancel", "label": label or "all"})]
        if re.search(r"\b(what|which|any|list|show)\b.*\b(timers?|alarms?|reminders?)\b", t):
            return [Call("timer", {"op": "list"})]
        m = re.match(r"^(?:please )?(?:set (?:a |an )?(?:timer|alarm)|timer|remind me)(.*)$", t)
        if m:
            rest = m.group(1)
            label = ""
            lm = re.search(r"\b(?:to|for|that|about)\s+(?!\d)(?!an? (?:hour|minute))(.+)$", rest)
            when_part = rest
            if lm:
                label = lm.group(1)
                when_part = rest[:lm.start()]
                # "for the pasta in 10 minutes": duration may sit inside the label
                if parse_duration(when_part) is None and parse_duration(label) is not None:
                    when_part, label = label, re.sub(_dur_words, "", label).strip()
            label = re.sub(r"^(in|at|for)\s+", "", label).strip(" ,") or ("reminder" if "remind" in t else "timer")
            secs = parse_duration(when_part)
            if secs:
                return [Call("timer", {"op": "set", "minutes": round(secs / 60, 2), "label": label})]
            at = re.search(r"\bat\s+(\d{1,2}(?::\d{2})?\s*(?:am|pm)?|noon|midnight)", rest)
            if at and parse_clock(at.group(1), local) is not None:
                return [Call("timer", {"op": "set", "at": at.group(1), "label": label})]
        m = re.match(r"^(?:please )?(?:make|take|save|add|write) (?:a )?note(?: that| saying| to say|:)?\s+(.{3,})$", t) \
            or re.match(r"^(?:note|jot) (?:that|down|this)[: ]\s*(.{3,})$", t)
        if m:
            return [Call("note", {"op": "save", "text": text.strip().rstrip("?")[-len(m.group(1)):]})]
    if "request" in kinds:
        download = parse_request(text)
        if download is not None:
            return [Call("request_media", {"title": download.title, "kind": download.kind,
                                           "year": download.year or 0, "season": download.season or 0,
                                           "room": download.room})]
    if "task" in kinds:
        m = re.match(r"^(?:when you (?:get|have) a (?:chance|minute|sec(?:ond)?)[, ]+)?(?:can you |could you |please )?"
                     r"(?:look into|research|find out(?: about)?|dig into)\s+(.{6,}?)"
                     r"(?:[, ]+(?:when you (?:get|have) a (?:chance|minute)|in the background|and get back to me))?$", t)
        if m:
            return [Call("later", {"task": m.group(1)})]
    if "time" in kinds:
        m = re.fullmatch(r"what(?:'s| is) (?:the date|the day|it) tomorrow|what day is (?:it )?tomorrow|"
                         r"what(?:'s| is) tomorrow(?:'s date)?", t)
        if m:
            return [Call("clock", {"op": "weekday", "date": "tomorrow"})]
        m = re.search(r"what day of the week (?:is|was|will be|falls on) (.+)$", t)
        if m:
            return [Call("clock", {"op": "weekday", "date": m.group(1)})]
        if re.fullmatch(r"(what(?:'s| is) the time|what time is it|what'?s the time( now)?|time( please)?|"
                        r"what(?:'s| is) (?:the date|today'?s date)( today)?|what day is it( today)?|"
                        r"what(?:'s| is) the date today|what is today)", t):
            return [Call("clock", {"op": "now"})]
        m = re.search(r"(?:how many (?:days|sleeps|weeks)|days|sleeps|weeks|how long) (?:until|till|til|to|left until) "
                      r"(.+)$", t)
        if m:
            return [Call("clock", {"op": "days_until", "date": m.group(1)})]
        m = re.search(r"what day (?:is|was|will be|falls on) (.+)$", t)
        if m and not re.fullmatch(r"it( today)?|today|it", m.group(1)):
            return [Call("clock", {"op": "weekday", "date": re.sub(r"\s+(?:on|this year|fall)$", "", m.group(1))})]
    if "math" in kinds:
        m = re.search(r"how many ([a-z°/]+(?: [a-z]+)?) (?:is|are|in) (-?\d+(?:\.\d+)?)\s*([a-z°/]+(?: [a-z]+)?)$", t)
        if m and unit(m.group(1)) and unit(m.group(3)):
            return [Call("convert", {"value": float(m.group(2)), "from": m.group(3), "to": m.group(1)})]
        m = re.search(r"split \$?(\d[\d,]*(?:\.\d+)?) (?:between |among |by )?(\w+)(?: ways| people)?\b", t)
        if m and _count(m.group(2)):
            return [Call("calc", {"expression": f"{m.group(1).replace(',', '')} / {_count(m.group(2))}"})]
        bill = re.search(r"\$?(\d[\d,]*(?:\.\d+)?)\b", t)
        tip = re.search(r"tip(?:ping)? (?:of )?(\d+(?:\.\d+)?)\s*%|(\d+(?:\.\d+)?)\s*% tip", t)
        if bill and tip and "total" in t:
            pct = tip.group(1) or tip.group(2)
            amount = bill.group(1).replace(",", "")
            if amount != pct:
                return [Call("calc", {"expression": f"{amount} * (1 + {pct}/100)"})]
        m = _CONVERT.search(t)
        if m and unit(m.group(2).strip()) and unit(m.group(3).strip()):
            return [Call("convert", {"value": float(m.group(1)), "from": m.group(2).strip(),
                                     "to": m.group(3).strip()})]
        expr = re.sub(r"^(what(?:'s| is)|whats|calculate|work out|compute|how much is)\s+", "", t)
        if _PURE_MATH.match(normalise_expression(expr).replace("sqrt", "").replace("**", "^")) and re.search(r"\d", expr):
            return [Call("calc", {"expression": expr})]
    if "memory" in kinds:
        return [Call("recall", {"query": text.strip().rstrip("?")})]
    if "house" in kinds and len(kinds) == 1:
        return [Call("house_state", {"what": _house_words(t)})]
    if kinds == ["lookup"] or ("lookup" in kinds and re.search(r"\b(look up|library|vault|according to)\b", t)):
        return [Call("lookup", {"query": _lookup_words(t)})]
    return []


_COUNTS = {"two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10}


def _count(word: str) -> int | None:
    if word.isdigit():
        return int(word) if 1 < int(word) <= 100 else None
    return _COUNTS.get(word)


def _house_words(t: str) -> str:
    w = re.sub(r"\b(is|are|the|my|any|anything|which|what(?:'s)?|in|on|off|playing|paused|right now|at the moment)\b",
               " ", t)
    return " ".join(w.split()) or "house"


def _lookup_words(t: str) -> str:
    q = re.sub(r"^(?:can you |could you |please )?(?:look up|tell me about|explain|define)\s+", "", t)
    q = re.sub(r"^according to the (?:library|vault)[, ]+", "", q)
    q = re.sub(r"\b(in the (?:library|vault)|on wikipedia)\b", "", q)
    return " ".join(q.split())[:120] or t[:120]


_dur_words = re.compile(r"\b(?:in\s+)?(?:\d+(?:\.\d+)?|an?|half an|one|two|three|five|ten|fifteen|twenty|thirty)"
                        r"\s*(?:seconds?|secs?|minutes?|mins?|hours?|hrs?)\b", re.IGNORECASE)


# ── the loop ─────────────────────────────────────────────────────────────

@dataclass
class Step:
    tool: str
    args: dict
    result: ToolResult
    thought: str = ""
    by: str = "model"        # model | rule


@dataclass
class AgentRun:
    kinds: list[str]
    steps: list[Step] = field(default_factory=list)
    ended: str = ""          # answer | cannot | limit | repeat | timeout | error | direct | none
    why: str = ""
    model_calls: int = 0
    seconds: float = 0.0
    skill_id: int | None = None

    @property
    def ok_steps(self) -> list[Step]:
        return [s for s in self.steps if s.result.ok]

    @property
    def tools_used(self) -> list[str]:
        return [s.tool for s in self.steps]

    def summary(self) -> dict:
        return {"kinds": self.kinds, "tools": self.tools_used, "ok": [s.result.ok for s in self.steps],
                "ended": self.ended, "model_calls": self.model_calls, "seconds": round(self.seconds, 2),
                "skill": self.skill_id}


def step_schema(tools: list[Tool]) -> dict:
    calls = [{"type": "object", "properties": {"tool": {"const": t.name}, "args": t.args},
              "required": ["tool", "args"], "additionalProperties": False} for t in tools]
    calls.append({"type": "object", "properties": {"tool": {"const": "answer"}}, "required": ["tool"],
                  "additionalProperties": False})
    calls.append({"type": "object", "properties": {"tool": {"const": "cannot"},
                                                   "why": {"type": "string", "maxLength": 100}},
                  "required": ["tool", "why"], "additionalProperties": False})
    return {"type": "object",
            "properties": {"thought": {"type": "string", "maxLength": 140}, "call": {"anyOf": calls}},
            "required": ["thought", "call"], "additionalProperties": False}


PLANNER = """You are the planning step of {name}, a home AI running offline. You don't talk to the person here: you pick the next step, and another step writes the reply afterwards.
Tools:
{tools}
- answer: the results below are enough to reply (or no tool is needed)
- cannot: no tool can get what's needed
Rules:
- Use a tool whenever the reply depends on the time or date, a calculation, a unit conversion, the house, a timer or note, something the person told you before, or a fact you'd want to look up. Never work numbers out in your head.
- One tool per step. Read each result before choosing the next. Don't repeat a call that already worked.
- If a tool failed, try a different tool or different words once; then choose cannot.
- Pick answer as soon as the results cover the question.
Reply with JSON only."""


def planner_messages(name: str, tools: list[Tool], text: str, speaker: str, ctx: ToolContext,
                     history: list[dict[str, str]], steps: list[Step], hint: str | None) -> list[dict[str, str]]:
    listed = "\n".join(f"- {t.name}: {t.purpose}" for t in tools)
    lines = [f"Now: {ctx.local.strftime('%A %-d %B %Y, %-I:%M %p')}."]
    if history:
        recent = history[-4:]
        lines.append("Recent conversation:\n" + "\n".join(
            f"{'Them' if m['role'] == 'user' else name}: {m['content'][:200]}" for m in recent))
    if hint:
        lines.append(hint)
    lines.append(f"{speaker.capitalize()} says: \"{text[:500]}\"")
    if steps:
        lines.append("Steps so far:")
        for i, s in enumerate(steps, 1):
            lines.append(f"{i}. {s.tool} {json.dumps(s.args, ensure_ascii=False)} -> "
                         f"{'OK' if s.result.ok else 'FAILED'}: {s.result.text[:OBS_CHARS]}")
    lines.append("Next step?")
    return [{"role": "system", "content": PLANNER.format(name=name, tools=listed)},
            {"role": "user", "content": "\n".join(lines)}]


def parse_step(raw: str, tools: list[Tool]) -> tuple[str, dict, str] | None:
    """(tool, args, thought) from the planner's JSON, or None if it isn't usable."""
    try:
        data = json.loads(raw)
        call = data["call"]
        name = str(call["tool"])
    except (ValueError, KeyError, TypeError):
        return None
    thought = " ".join(str(data.get("thought", "")).split())[:140]
    if name == "answer":
        return "answer", {}, thought
    if name == "cannot":
        return "cannot", {"why": str(call.get("why", ""))[:100]}, thought
    if not any(t.name == name for t in tools):
        return None
    args = call.get("args") or {}
    return name, args if isinstance(args, dict) else {}, thought


class Harness:
    def __init__(self, brain, *, work=None, knowledge=None):
        self.brain = brain
        self.work = work
        self.knowledge = knowledge

    @property
    def settings(self):
        return self.brain.settings

    def context(self, session, speaker: str, kind: str, now: float | None = None,
                origin: str = "owner") -> ToolContext:
        clock = getattr(self.brain, "clock", time.time)
        return ToolContext(brain=self.brain, session=session, speaker=speaker, kind=kind,
                           now=clock() if now is None else now, timezone=self.settings.timezone,
                           work=self.work, knowledge=self.knowledge, origin=origin)

    def tool_names(self, session, speaker: str, kind: str) -> list[Tool]:
        """The tools offered right now, for the capabilities line."""
        return registry(self.context(session, speaker, kind))

    def wanted(self, text: str) -> list[str]:
        return route(text) if self.settings.agent else []

    async def run(self, text: str, speaker: str, session, kind: str, history: list[dict[str, str]],
                  kinds: list[str] | None = None, origin: str = "owner") -> AgentRun:
        s = self.settings
        started = time.monotonic()
        kinds = route(text) if kinds is None else kinds
        run = AgentRun(kinds=kinds)
        ctx = self.context(session, speaker, kind, origin=origin)
        tools = registry(ctx)
        by_name = {t.name: t for t in tools}
        budget = {"voice": s.agent_voice_s, "chat": s.agent_chat_s}.get(kind, s.agent_background_s)
        max_steps = {"voice": s.agent_voice_steps, "chat": s.agent_chat_steps}.get(kind, s.agent_background_steps)
        try:
            # Direct calls first: no model, certain.
            for call in direct(text, kinds, ctx.local):
                tool = by_name.get(call.tool)
                if tool is None:
                    continue
                res = await run_tool(tool, call.args, ctx, timeout_s=s.agent_tool_timeout_s)
                run.steps.append(Step(call.tool, call.args, res, by="rule"))
            if run.steps and all(st.result.ok for st in run.steps) and not _uncovered(kinds, run):
                run.ended = "direct"
                return run
            if run.steps and kind == "voice" and {st.tool for st in run.steps} <= {"recall", "lookup"}:
                run.ended, run.why = "direct", "nothing found"   # voice: no slower second try
                return run
            if (run.steps and set(_uncovered(kinds, run)) <= {"memory"} and personal_question(text)
                    and any(st.tool == "recall" for st in run.steps)):
                # Recall already searched facts, past talks, notes and memories for this. Asking the planner
                # to search again only spends ~20 s on the Orin and invites a guess (16 Dec: the dentist).
                run.ended, run.why = "direct", "nothing saved"
                return run
            hint = None
            if self.work is not None:
                skill = await asyncio.to_thread(self.work.match_skill, text)
                if skill is not None and all(t in by_name for t in skill.tools):
                    run.skill_id = skill.id
                    hint = f"A way that worked before for \"{skill.applies}\": {skill.steps}"
            seen: set[str] = {json.dumps([st.tool, st.args], sort_keys=True) for st in run.steps}
            while len(run.steps) < max_steps:
                left = budget - (time.monotonic() - started)
                if left < 1.0:
                    run.ended = "timeout"
                    break
                messages = planner_messages(s.assistant_name, tools, text, speaker, ctx, history, run.steps, hint)
                extra = {"response_format": {"type": "json_schema",
                                             "json_schema": {"name": "step", "schema": step_schema(tools)}}}
                turn = Turn(kind=kind if kind in ("voice", "chat") else "background", user=f"agent:{speaker}")
                run.model_calls += 1
                try:
                    raw = await asyncio.wait_for(
                        self.brain.engine.complete(turn, messages, max_tokens=s.agent_step_tokens, temperature=0.0,
                                                   extra=extra), min(left, s.agent_step_timeout_s))
                except asyncio.TimeoutError:
                    run.ended = "timeout"
                    break
                parsed = parse_step(raw, tools)
                if parsed is None:
                    run.ended, run.why = "error", "unparseable step"
                    break
                name, args, thought = parsed
                if name in ("answer", "cannot"):
                    run.ended, run.why = name, args.get("why", "") or thought
                    break
                key = json.dumps([name, args], sort_keys=True)
                if key in seen:
                    run.ended, run.why = "repeat", f"repeated {name}"
                    break
                seen.add(key)
                res = await run_tool(by_name[name], args, ctx, timeout_s=s.agent_tool_timeout_s)
                run.steps.append(Step(name, args, res, thought))
            else:
                run.ended = run.ended or "limit"
        except (TurnRejected, TurnPreempted, LLMError) as exc:
            run.ended, run.why = "error", type(exc).__name__
        finally:
            run.seconds = time.monotonic() - started
            logger.info("agent %r -> %s", text[:80], run.summary())
        return run

    # ── after the reply: learning ─────────────────────────────────────────
    def after(self, text: str, run: AgentRun, speaker: str, origin: str = "owner") -> None:
        """Count a skill's use, and queue a new skill when several tools worked together."""
        if self.work is None:
            return
        won = run.ended in ("answer", "direct") and bool(run.ok_steps)
        if run.skill_id is not None:
            self.work.used_skill(run.skill_id, won)
        model_steps = [st for st in run.steps if st.by == "model" and st.result.ok]
        if won and len(model_steps) >= 2 and run.skill_id is None:
            self.work.add_job("skill", {"ask": text[:300], "steps": [
                {"tool": st.tool, "args": st.args, "result": st.result.text[:160]} for st in model_steps]},
                owner=speaker, origin=origin,
                unique=" ".join(st.tool for st in model_steps) + "|" + text[:60].lower())


# ── the check before answering ──────────────────────────────────────────

_NEEDS = {
    "time": ("clock",),
    "math": ("calc", "convert"),
    "house": ("house_state", "house_do"),
    "memory": ("recall", "note"),
    "lookup": ("lookup",),
    "task": ("timer", "note", "later"),
    **route_needs(),   # speak/request/shopping/bins/tapline, from sc/tasks.py
}
_COULDNT = {
    "time": "You couldn't check the date or time for this. Say so; don't guess dates or day counts.",
    "math": "You couldn't calculate this exactly. Say you couldn't work it out reliably; don't give a number.",
    "house": "You couldn't read or change the house for this. Say so plainly; never claim a change happened.",
    "speak": "You couldn't speak that through a house speaker. Say so plainly; never claim it was said.",
    "request": ("That download couldn't be started. Say plainly that nothing was downloaded and why; "
                "never claim a title was added or is downloading."),
    "shopping": ("That couldn't be added to the shopping list. Say plainly that it wasn't "
                 "added and why; never claim it's on the list."),
    "bins": ("You couldn't speak the bins reminder. Say so plainly; never invent which "
             "bin or which night."),
    "tapline": ("That Tapline routine couldn't be run. Say plainly that it wasn't run "
                "and why; never claim it ran."),
    "memory": ("Your notes search found nothing for this. If what you remember or what was said earlier in "
               "this conversation answers it, answer from that. Otherwise say plainly that you don't know or "
               "weren't told; don't guess, and don't invent a name, number, date or detail."),
    "lookup": ("You couldn't look this up offline. Answer only if you're sure from your own knowledge, and say "
               "it's from memory and might be out of date; otherwise say you don't know."),
    "task": "That couldn't be done. Say plainly what didn't happen.",
}


def _uncovered(kinds: list[str], run: AgentRun) -> list[str]:
    """Kinds of question no successful step has answered yet. A spurious "lookup" (from "how many ...")
    counts as answered once anything else was."""
    ok_tools = {st.tool for st in run.ok_steps}
    missing = [k for k in kinds if k in _NEEDS and not ok_tools.intersection(_NEEDS[k])]
    if "lookup" in missing and ok_tools:
        missing.remove("lookup")
    return missing


def found_block(run: AgentRun) -> str | None:
    """'What you found' for the reply prompt: results that worked, and what couldn't be checked."""
    if not run.steps and run.ended not in ("cannot", "timeout", "error"):
        return None
    lines = ["## What you found just now (your tools, checked by code)"]
    for st in run.steps:
        if st.result.ok:
            src = f" [source: {st.result.source}]" if st.result.source else ""
            lines.append(f"- {st.tool}: {st.result.text[:OBS_CHARS]}{src}")
        else:
            lines.append(f"- {st.tool} FAILED: {st.result.text[:200]}")
    ok_tools = {st.tool for st in run.ok_steps}
    missing = [k for k in run.kinds if k in _NEEDS and not ok_tools.intersection(_NEEDS[k])]
    # A lookup answered from memory, notes or the house also counts.
    if "lookup" in missing and ok_tools - {"clock"}:
        missing.remove("lookup")
    for k in missing:
        lines.append(_COULDNT[k])
    if any(st.tool == "lookup" and st.result.ok for st in run.steps):
        lines.append("Use only what the library passages say for the facts, and name the source in a few words.")
    if any(st.tool in ("calc", "convert") and st.result.ok for st in run.steps):
        lines.append("Give the exact figure from the calculation, rounded sensibly; don't redo the maths.")
    if any(st.tool == "clock" and st.result.ok for st in run.steps):
        lines.append("Use the date, weekday and day count from the clock exactly as given; don't count days yourself.")
        for st in run.ok_steps:
            days = st.result.data.get("days") if st.tool == "clock" and st.result.data else None
            if days is not None:
                lines.append(f"The count is {days} days. Say {days}, and no other count.")
    if any(st.tool == "timer" and st.result.ok and st.result.text.startswith("Set ") for st in run.steps):
        lines.append("Confirm it in a few words: say what it's for and when, as the timer line gives them.")
    if any(st.result.ok and st.result.data.get("task") and "Say yes" in st.result.text
           and st.tool != "request_media" for st in run.steps):
        lines.append("That task is waiting on their confirmation: relay the question exactly "
                     "as given, and don't claim anything has happened yet.")
    if any(st.tool == "request_media" and st.result.ok for st in run.steps):
        lines.append("That download request is waiting on Jack's confirmation (or was already in the "
                     "library): relay the exact title/year and the question as given, and don't claim "
                     "anything is downloading yet.")
    if any(st.tool == "later" and st.result.ok for st in run.steps):
        lines.append("You've started on it in the background: say you're on it and will get back to them, and "
                     "don't answer it now.")
    lines.append("Reply in your own voice. Don't mention tools, steps or this note.")
    return "\n".join(lines)


def numbers_in(text: str) -> set[str]:
    out = set()
    for n in re.findall(r"-?\d[\d,]*(?:\.\d+)?", text):
        n = n.replace(",", "")
        if "." in n:
            n = n.rstrip("0").rstrip(".")
        out.add(n)
    return out


def reply_matches(run: AgentRun, reply: str) -> bool | None:
    """After the reply: does it carry the calculated figure? None when there was nothing to check."""
    figures = [st.result.data.get("value") for st in run.ok_steps if st.tool in ("calc", "convert")]
    if not figures:
        return None
    said = numbers_in(reply)
    for v in figures:
        if v is None:
            continue
        cands = {f"{v:.0f}", f"{v:.1f}", f"{v:.2f}", f"{v:g}"}
        cands = {c.rstrip("0").rstrip(".") if "." in c else c for c in cands}
        if not cands & said:
            return False
    return True
