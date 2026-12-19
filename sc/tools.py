"""Cortana's typed tools. Each tool has a name, one line saying what it's for, a JSON schema for its
arguments (turned into a grammar by llama-server, so a 4B model can't produce a malformed call), and a
function that does the work in code and returns plain text plus whether it worked.

The code does the exact work a small model gets wrong: arithmetic, dates, unit conversion, reading the
house's real state, timers, notes and search. The model only chooses which tool and with what words.
"""

from __future__ import annotations

import ast
import asyncio
import logging
import math
import operator
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sc.home import Catalog, norm
from sc.memory_gate import OWNER, accept, as_told, provenance_label
from sc.selfmodel import log_action
from sc.tasks import Registry, TaskContext, available_tasks

logger = logging.getLogger("sc.tools")


@dataclass
class ToolContext:
    brain: object                 # sc.brain.Brain
    session: object               # sc.memory.Session
    speaker: str
    kind: str                     # voice | chat | background
    now: float
    timezone: str
    work: object | None = None    # sc.workspace.WorkStore
    knowledge: object | None = None  # sc.knowledge.Knowledge
    origin: str = OWNER           # turn origin (sc/memory_gate.py); test/unknown write nothing

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @property
    def local(self) -> datetime:
        return datetime.fromtimestamp(self.now, self.tz)


@dataclass
class ToolResult:
    ok: bool
    text: str
    source: str = ""              # for lookups: where the text came from
    data: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Tool:
    name: str
    purpose: str
    args: dict                     # JSON schema (type object)
    run: Callable[[dict, ToolContext], Awaitable[ToolResult]]
    category: str = ""             # what kind of question it answers: time, math, house, memory, lookup, task


# ── calculator ───────────────────────────────────────────────────────────

_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
        ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod, ast.Pow: operator.pow,
        ast.USub: operator.neg, ast.UAdd: operator.pos}
_FUNCS = {"sqrt": math.sqrt, "abs": abs, "round": round, "min": min, "max": max, "log": math.log,
          "log10": math.log10, "ln": math.log, "sin": math.sin, "cos": math.cos, "tan": math.tan,
          "floor": math.floor, "ceil": math.ceil, "exp": math.exp}
_NAMES = {"pi": math.pi, "e": math.e}


def _eval(node):
    if isinstance(node, ast.Expression):
        return _eval(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return node.value
    if isinstance(node, ast.BinOp) and type(node.op) in _OPS:
        left, right = _eval(node.left), _eval(node.right)
        if isinstance(node.op, ast.Pow) and (abs(right) > 1000 or abs(left) > 1e6):
            raise ValueError("number too big")
        return _OPS[type(node.op)](left, right)
    if isinstance(node, ast.UnaryOp) and type(node.op) in _OPS:
        return _OPS[type(node.op)](_eval(node.operand))
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _FUNCS and not node.keywords:
        return _FUNCS[node.func.id](*[_eval(a) for a in node.args])
    if isinstance(node, ast.Name) and node.id in _NAMES:
        return _NAMES[node.id]
    raise ValueError("not plain arithmetic")


_WORD_OPS = [(r"\bplus\b", "+"), (r"\bminus\b", "-"), (r"\btimes\b|\bmultiplied by\b", "*"),
             (r"\bdivided by\b|\bover\b", "/"), (r"\bsquared\b", "**2"), (r"\bcubed\b", "**3"),
             (r"\bsquare root of\b", "sqrt"), (r"\bto the power of\b", "**"), (r"\bmod\b", "%")]


def normalise_expression(expr: str) -> str:
    s = expr.lower().strip().rstrip("?.=")
    s = re.sub(r"^(what(?:'s| is)|calculate|work out|compute|how much is|whats)\s+", "", s)
    s = re.sub(r"(\d),(\d{3})", r"\1\2", s)
    s = re.sub(r"(\d),(\d{3})", r"\1\2", s)
    s = s.replace("$", "").replace("×", "*").replace("÷", "/").replace("^", "**")
    for pat, rep in _WORD_OPS:
        s = re.sub(pat, rep, s)
    # "15% of 80" -> (15/100)*80 ; "80 + 15%" -> 80*(1+15/100) ; "80 - 15%" -> 80*(1-15/100)
    s = re.sub(r"([\d.]+)\s*%\s*of\s*", r"(\1/100)*", s)
    s = re.sub(r"([\d.)]+)\s*([+-])\s*([\d.]+)\s*%", r"\1*(1\2\3/100)", s)
    s = re.sub(r"([\d.]+)\s*%", r"(\1/100)", s)
    s = re.sub(r"(\d)\s*x\s*(\d)", r"\1*\2", s)
    s = re.sub(r"\bsqrt\s+([\d.]+)", r"sqrt(\1)", s)
    return s.strip()


def calculate(expr: str) -> float:
    s = normalise_expression(expr)
    if not s or len(s) > 200:
        raise ValueError("no expression")
    return _eval(ast.parse(s, mode="eval"))


def fmt_number(x: float) -> str:
    if isinstance(x, int) or (isinstance(x, float) and x.is_integer() and abs(x) < 1e15):
        return f"{int(x):,}"
    if abs(x) >= 1000:
        return f"{x:,.2f}"
    return f"{x:.6g}"


# ── unit conversion ──────────────────────────────────────────────────────

_UNITS: dict[str, tuple[str, float]] = {
    # length (metres)
    "mm": ("length", 0.001), "cm": ("length", 0.01), "m": ("length", 1.0), "km": ("length", 1000.0),
    "in": ("length", 0.0254), "ft": ("length", 0.3048), "yd": ("length", 0.9144), "mi": ("length", 1609.344),
    # mass (kg)
    "g": ("mass", 0.001), "kg": ("mass", 1.0), "t": ("mass", 1000.0), "oz": ("mass", 0.028349523125),
    "lb": ("mass", 0.45359237), "st": ("mass", 6.35029318),
    # volume (litres)
    "ml": ("volume", 0.001), "l": ("volume", 1.0), "cup": ("volume", 0.25), "tsp": ("volume", 0.005),
    "tbsp": ("volume", 0.02), "floz": ("volume", 0.0295735), "gal": ("volume", 3.78541), "pt": ("volume", 0.568261),
    # speed (m/s)
    "kmh": ("speed", 1 / 3.6), "mph": ("speed", 0.44704), "ms": ("speed", 1.0), "kn": ("speed", 0.514444),
    # area (m²)
    "m2": ("area", 1.0), "ha": ("area", 10000.0), "acre": ("area", 4046.8564224), "km2": ("area", 1e6),
    "ft2": ("area", 0.09290304),
    # data (bytes)
    "kb": ("data", 1e3), "mb": ("data", 1e6), "gb": ("data", 1e9), "tb": ("data", 1e12),
    # energy (joules)
    "kj": ("energy", 1000.0), "kcal": ("energy", 4184.0), "kwh": ("energy", 3.6e6), "wh": ("energy", 3600.0),
    # temperature handled separately
    "c": ("temp", 0.0), "f": ("temp", 0.0), "k": ("temp", 0.0),
}
_UNIT_ALIASES = {
    "millimetre": "mm", "millimeter": "mm", "centimetre": "cm", "centimeter": "cm", "metre": "m", "meter": "m",
    "kilometre": "km", "kilometer": "km", "kms": "km", "inch": "in", "inches": "in", "foot": "ft", "feet": "ft",
    "yard": "yd", "mile": "mi", "miles": "mi", "gram": "g", "kilogram": "kg", "kilo": "kg", "kilos": "kg",
    "tonne": "t", "ton": "t", "ounce": "oz", "pound": "lb", "lbs": "lb", "stone": "st", "millilitre": "ml",
    "milliliter": "ml", "litre": "l", "liter": "l", "cups": "cup", "teaspoon": "tsp", "tablespoon": "tbsp",
    "gallon": "gal", "pint": "pt", "km/h": "kmh", "kph": "kmh", "m/s": "ms", "knot": "kn", "knots": "kn",
    "hectare": "ha", "acres": "acre", "celsius": "c", "centigrade": "c", "fahrenheit": "f", "kelvin": "k",
    "°c": "c", "°f": "f", "degc": "c", "degf": "f", "kilojoule": "kj", "calorie": "kcal", "calories": "kcal",
    "cal": "kcal", "kilowatt hour": "kwh", "kilowatt hours": "kwh", "sq m": "m2", "square metre": "m2",
    "square metres": "m2", "square meter": "m2", "square feet": "ft2", "sq ft": "ft2", "gigabyte": "gb",
    "megabyte": "mb", "terabyte": "tb", "kilobyte": "kb", "fl oz": "floz",
}
UNIT_NAMES = sorted(_UNITS)


def unit(name: str) -> str | None:
    n = name.strip().lower().rstrip(".")
    if n in _UNITS:
        return n
    n = _UNIT_ALIASES.get(n, _UNIT_ALIASES.get(n.rstrip("s"), n.rstrip("s")))
    return n if n in _UNITS else None


def convert(value: float, src: str, dst: str) -> float:
    a, b = unit(src), unit(dst)
    if a is None or b is None:
        raise ValueError(f"unknown unit {src if a is None else dst}")
    ka, kb = _UNITS[a][0], _UNITS[b][0]
    if ka != kb:
        raise ValueError(f"can't convert {ka} to {kb}")
    if ka == "temp":
        c = {"c": value, "f": (value - 32) * 5 / 9, "k": value - 273.15}[a]
        return {"c": c, "f": c * 9 / 5 + 32, "k": c + 273.15}[b]
    return value * _UNITS[a][1] / _UNITS[b][1]


# ── dates ────────────────────────────────────────────────────────────────

_MONTHS = {m: i for i, m in enumerate(["january", "february", "march", "april", "may", "june", "july", "august",
                                        "september", "october", "november", "december"], 1)}
_MONTHS.update({k[:3]: v for k, v in list(_MONTHS.items())})
_MONTHS["sept"] = 9
_DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
_NAMED = {"christmas": (12, 25), "christmas day": (12, 25), "christmas eve": (12, 24), "boxing day": (12, 26),
          "new year's eve": (12, 31), "new years eve": (12, 31), "new year's day": (1, 1), "new year": (1, 1),
          "new years": (1, 1), "anzac day": (4, 25), "australia day": (1, 26), "valentine's day": (2, 14),
          "valentines day": (2, 14), "halloween": (10, 31)}


def parse_date(text: str, today: date) -> date | None:
    """YYYY-MM-DD, D Month [YYYY], Month D [YYYY], today/tomorrow/yesterday, next Friday, a named day.
    A day-month with no year means the next one on or after today."""
    s = text.strip().lower().rstrip("?.")
    s = re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", s)
    s = re.sub(r"^(?:(?:the|on|until|till|til|to|is|be)\s+)+", "", s)
    s = re.sub(r"(\d) of ([a-z])", r"\1 \2", s)            # "11 of january"
    s = re.sub(r"\s+(?:this year|next year)$", "", s)
    if not s:
        return None
    if s in ("today", "now"):
        return today
    if s == "tomorrow":
        return today + timedelta(days=1)
    if s == "yesterday":
        return today - timedelta(days=1)
    m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", s)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?", s)   # Australian D/M/Y
    if m:
        y = int(m.group(3)) if m.group(3) else None
        y = (2000 + y) if y is not None and y < 100 else y
        return _resolve(int(m.group(1)), int(m.group(2)), y, today)
    m = re.fullmatch(r"(next |this )?(" + "|".join(_DAYS) + r")", s)
    if m:
        ahead = (_DAYS.index(m.group(2)) - today.weekday()) % 7
        if ahead == 0 or m.group(1) == "next ":
            ahead = ahead or 7
        return today + timedelta(days=ahead)
    for name, (mo, d) in _NAMED.items():
        if s == name or s == f"{name} {today.year}" or re.fullmatch(rf"{re.escape(name)} (\d{{4}})", s):
            y = re.search(r"(\d{4})", s)
            return _resolve(d, mo, int(y.group(1)) if y else None, today)
    m = re.fullmatch(r"(\d{1,2}) ([a-z]+)(?: (\d{4}))?", s) or None
    if m and m.group(2) in _MONTHS:
        return _resolve(int(m.group(1)), _MONTHS[m.group(2)], int(m.group(3)) if m.group(3) else None, today)
    m = re.fullmatch(r"([a-z]+) (\d{1,2})(?:,? (\d{4}))?", s)
    if m and m.group(1) in _MONTHS:
        return _resolve(int(m.group(2)), _MONTHS[m.group(1)], int(m.group(3)) if m.group(3) else None, today)
    return None


def _resolve(d: int, mo: int, y: int | None, today: date) -> date | None:
    try:
        if y is not None:
            return date(y, mo, d)
        cand = date(today.year, mo, d)
        return cand if cand >= today else date(today.year + 1, mo, d)
    except ValueError:
        return None


def say_date(d: date) -> str:
    return f"{_DAYS[d.weekday()].capitalize()} {d.day} {list(_MONTHS)[d.month - 1].capitalize()} {d.year}"


# ── durations and clock times ────────────────────────────────────────────

_NUMWORDS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
             "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "fifteen": 15, "twenty": 20,
             "thirty": 30, "forty": 40, "forty five": 45, "fifty": 50, "sixty": 60, "ninety": 90, "half an": 0.5,
             "a couple of": 2, "couple of": 2, "a few": 3}
_DUR = re.compile(r"(\d+(?:\.\d+)?|" + "|".join(sorted(map(re.escape, _NUMWORDS), key=len, reverse=True))
                  + r")\s*(seconds?|secs?|minutes?|mins?|hours?|hrs?|h|m|s)\b", re.IGNORECASE)


def parse_duration(text: str) -> float | None:
    """Seconds in '10 minutes', 'an hour and a half', '1h 30m', 'half an hour'."""
    t = text.lower()
    total = 0.0
    found = False
    if re.search(r"\bhalf an hour\b", t):
        total += 1800
        found = True
        t = re.sub(r"\bhalf an hour\b", " ", t)
    for m in _DUR.finditer(t):
        n = m.group(1).lower()
        val = float(_NUMWORDS[n]) if n in _NUMWORDS else float(n)
        u = m.group(2).lower()
        total += val * (3600 if u.startswith("h") else 60 if u.startswith("m") else 1)
        found = True
    if re.search(r"\band a half\b", t) and found:
        total += 1800 if re.search(r"hour", t) else 30
    return total if found and total > 0 else None


def parse_clock(text: str, now: datetime) -> datetime | None:
    """'7:30', '7pm', '19:30', 'noon', 'midnight' -> the next such time after now."""
    t = text.lower().strip()
    if "noon" in t or "midday" in t:
        h, mi = 12, 0
    elif "midnight" in t:
        h, mi = 0, 0
    else:
        m = re.search(r"\b(\d{1,2})(?::|\.)?(\d{2})?\s*(am|pm|a\.m\.|p\.m\.)?\b", t)
        if not m or (m.group(2) is None and m.group(3) is None and ":" not in t):
            return None
        h, mi = int(m.group(1)), int(m.group(2) or 0)
        ap = (m.group(3) or "").replace(".", "")
        if ap == "pm" and h < 12:
            h += 12
        elif ap == "am" and h == 12:
            h = 0
        elif not ap and h < 12 and h <= now.hour and h + 12 > now.hour:
            h += 12  # "at 7" at 3 PM means 7 PM
        if h > 23 or mi > 59:
            return None
    target = now.replace(hour=h, minute=mi, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return target


def say_duration(seconds: float) -> str:
    seconds = round(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    parts = []
    if h:
        parts.append(f"{h} hour{'s' if h != 1 else ''}")
    if m:
        parts.append(f"{m} minute{'s' if m != 1 else ''}")
    if s and not h:
        parts.append(f"{s} second{'s' if s != 1 else ''}")
    return " and ".join(parts) or "0 seconds"


def say_time(dt: datetime) -> str:
    return dt.strftime("%-I:%M %p").replace(":00 ", " ") if dt.minute == 0 else dt.strftime("%-I:%M %p")


# ── tool functions ───────────────────────────────────────────────────────

async def t_clock(args: dict, ctx: ToolContext) -> ToolResult:
    op = args.get("op", "now")
    local = ctx.local
    today = local.date()
    if op == "now":
        return ToolResult(True, f"It is {say_time(local)} on {say_date(today)} ({local.tzname()}).")
    target = parse_date(str(args.get("date", "")), today)
    if op == "add_days":
        days = int(args.get("days") or 0)
        base = target or today
        d = base + timedelta(days=days)
        return ToolResult(True, f"{days} days after {say_date(base)} is {say_date(d)}.")
    if target is None:
        return ToolResult(False, f"I couldn't read the date '{args.get('date', '')}'.")
    if op == "weekday":
        return ToolResult(True, f"{target.isoformat()} is a {_DAYS[target.weekday()].capitalize()} ({say_date(target)}).")
    if op == "days_until":
        n = (target - today).days
        if n < 0:
            return ToolResult(True, f"{say_date(target)} was {-n} days ago.")
        weeks, rest = divmod(n, 7)
        extra = f" (that's {weeks} week{'s' if weeks != 1 else ''}{f' and {rest} days' if rest else ''})" if n >= 14 else ""
        return ToolResult(True, f"{say_date(target)} is {n} day{'s' if n != 1 else ''} away{extra}.", data={"days": n})
    return ToolResult(False, f"unknown clock op {op}")


async def t_calc(args: dict, ctx: ToolContext) -> ToolResult:
    expr = str(args.get("expression", ""))
    try:
        value = calculate(expr)
    except (ValueError, SyntaxError, TypeError, ZeroDivisionError, OverflowError) as exc:
        return ToolResult(False, f"I couldn't calculate '{expr}': {exc or 'not plain arithmetic'}.")
    return ToolResult(True, f"{normalise_expression(expr)} = {fmt_number(value)}", data={"value": value})


async def t_convert(args: dict, ctx: ToolContext) -> ToolResult:
    try:
        value = float(args.get("value"))
        out = convert(value, str(args.get("from", "")), str(args.get("to", "")))
    except (TypeError, ValueError) as exc:
        return ToolResult(False, f"I couldn't convert that: {exc}.")
    shown = round(out, 2) if abs(out) >= 1 else round(out, 4)
    return ToolResult(True, f"{fmt_number(value)} {args.get('from')} = {fmt_number(shown)} {args.get('to')}",
                      data={"value": out})


def _match_items(cat: Catalog, what: str):
    w = norm(what)
    words = [x for x in w.split() if x not in ("the", "is", "are", "on", "off", "in", "state", "status", "of")]
    if not words or w in ("house", "everything", "all", "home"):
        return cat.items
    hits = []
    for item in cat.items:
        hay = norm(" ".join([item.name, item.area, item.domain, item.id, *item.aliases]))
        if all(x in hay or x.rstrip("s") in hay for x in words):
            hits.append(item)
    if not hits:  # any word
        for item in cat.items:
            hay = norm(" ".join([item.name, item.area, item.domain, *item.aliases]))
            if any(len(x) > 2 and x.rstrip("s") in hay for x in words):
                hits.append(item)
    return hits


async def t_house_state(args: dict, ctx: ToolContext) -> ToolResult:
    home = getattr(ctx.brain, "home", None)
    cat = home.catalog if home is not None else None
    if cat is None:
        return ToolResult(False, "Home Assistant isn't connected, so I can't read the house.")
    what = str(args.get("what", ""))
    # Presence is household data (Phase 6): person items and who's-home
    # readings are owner/household only, whatever the model asked the tool.
    role = ctx.brain.tasks.role(ctx.speaker) if getattr(ctx.brain, "tasks", None) else "anyone"
    presence_visible = role in ("owner", "household")
    wants_presence = bool(re.search(r"\b(?:home|presence|who|person|people|away|occupied|occupancy)\b",
                                    what.lower()))
    if wants_presence and not presence_visible:
        return ToolResult(False, "I don't share who's home outside the household.")
    hits = _match_items(cat, what)
    lines = []
    if cat.mode and (not what.strip() or "mode" in what.lower()):
        lines.append(f"House Mode is {cat.mode}")
    if wants_presence and presence_visible:
        from sc.home import render_occupancy, render_presence

        settings = getattr(ctx.brain, "settings", None)
        lines.append(render_presence(
            cat, ctx.now,
            debounce_s=float(getattr(settings, "presence_debounce_s", 120.0)),
            stale_s=float(getattr(settings, "presence_stale_s", 300.0))).rstrip("."))
        occupancy = render_occupancy(
            cat, ctx.now, stale_s=float(getattr(settings, "presence_stale_s", 300.0)))
        if occupancy:
            lines.append(occupancy.rstrip("."))
    for item in hits[:12]:
        if item.domain == "script" or (item.domain == "person" and not presence_visible):
            continue
        if not presence_visible and item.domain == "binary_sensor" \
                and (item.device_class == "occupancy" or "occupancy" in item.id):
            continue
        state = item.state or "unknown"
        extra = f", playing {item.title}" if item.title else ""
        lines.append(f"{item.name}{f' ({item.area})' if item.area else ''}: {state}{extra}")
    if not lines:
        return ToolResult(False, f"Nothing in the house matches '{args.get('what', '')}'.")
    age = max(0, int(ctx.now - cat.ts)) if cat.ts else None
    when = f" (as of {say_duration(age)} ago)" if age and age > 120 else ""
    return ToolResult(True, "; ".join(lines) + when + ".")


async def t_house_do(args: dict, ctx: ToolContext) -> ToolResult:
    from sc.agency import build_tools

    home = getattr(ctx.brain, "home", None)
    if home is None or home.catalog is None:
        return ToolResult(False, "Home Assistant isn't connected, so nothing was changed.")
    choice = str(args.get("action", ""))
    tool = next((t for t in build_tools(home.catalog, getattr(ctx.brain, 'settings', None)) if t.id == choice), None)
    if tool is None:
        return ToolResult(False, f"'{choice}' isn't something KEEP lets me do right now.")
    wait = ctx.brain.settings.home_wait_voice_s if ctx.kind == "voice" else ctx.brain.settings.home_wait_chat_s
    note = await home.run(tool.command, ctx.speaker, wait)
    done = not re.search(r"\b(NOT|didn't|couldn't|failed|refused|no answer|isn't)\b", note)
    return ToolResult(done, note, data={"action": choice})


def task_registry(ctx: ToolContext) -> Registry:
    """The brain's task registry (sc/tasks.py), or one built from settings
    for callers that don't carry it (tests)."""
    reg = getattr(ctx.brain, "tasks", None)
    return reg if reg is not None else Registry(getattr(ctx.brain, "settings", None))


def task_context(ctx: ToolContext, *, source: str = "tool") -> TaskContext:
    brain = ctx.brain
    settings = getattr(brain, "settings", None)
    wait = 4.0
    if settings is not None:
        wait = settings.home_wait_voice_s if ctx.kind == "voice" else settings.home_wait_chat_s
    return TaskContext(person=ctx.speaker, settings=settings,
                       home=getattr(brain, "home", None),
                       speaker=getattr(brain, "speaker", None),
                       requests=getattr(brain, "requests", None),
                       work=ctx.work if ctx.work is not None else getattr(brain, "work", None),
                       wait=wait, now=ctx.now, source=source, origin=ctx.origin,
                       swap=getattr(brain, "swap", None), llm=getattr(brain, "llm", None),
                       remember=getattr(brain, "_remember_observation", None))


async def t_task(name: str, args: dict, ctx: ToolContext) -> ToolResult:
    """Run one registered task (sc/tasks.py) through the uniform path: the
    registry checks enabled/tier/who/args in code, confirm-tier tasks create
    their pending action (or, for request_media, its own confirm echo), and
    the executor's honest note comes back. The model only picked the task."""
    outcome = await task_registry(ctx).run(name, dict(args), task_context(ctx))
    return ToolResult(outcome.ok, outcome.note, data=outcome.data)


async def t_speak(args: dict, ctx: ToolContext) -> ToolResult:
    """Speak a message through one house speaker (the speak task). Kept as a
    named tool function; the work is the registry's."""
    return await t_task("speak", args, ctx)


async def t_request_media(args: dict, ctx: ToolContext) -> ToolResult:
    """Start a movie/TV download request (the request_media task). This never
    downloads by itself: it confirms the exact title/year with Jack first."""
    return await t_task("request_media", args, ctx)


async def t_timer(args: dict, ctx: ToolContext) -> ToolResult:
    work = ctx.work
    if work is None:
        return ToolResult(False, "I can't keep timers right now.")
    op = args.get("op", "set")
    if op == "list":
        live = work.timers(ctx.session)
        if not live:
            return ToolResult(True, "No timers or reminders are set.")
        return ToolResult(True, "; ".join(
            f"{t.label}: {say_time(datetime.fromtimestamp(t.due, ctx.tz))} (in {say_duration(t.due - ctx.now)})"
            for t in live[:8]) + ".")
    if op == "cancel":
        gone = work.cancel_timer(ctx.session, str(args.get("label", "")), now=ctx.now)
        if not gone:
            return ToolResult(False, "I couldn't tell which timer to cancel." if work.timers(ctx.session)
                              else "There are no timers to cancel.")
        return ToolResult(True, "Cancelled: " + ", ".join(t.label for t in gone) + ".")
    label = " ".join(str(args.get("label", "")).split())[:120] or "timer"
    due = None
    if args.get("minutes"):
        try:
            mins = float(args["minutes"])
        except (TypeError, ValueError):
            mins = 0
        if 0 < mins <= 60 * 24 * 7:
            due = ctx.now + mins * 60
    if due is None and args.get("at"):
        at = parse_clock(str(args["at"]), ctx.local)
        if at is not None:
            due = at.timestamp()
    if due is None:
        return ToolResult(False, "I need how long (minutes) or a clock time for that.")
    tid = work.add_timer(ctx.speaker, label, due, now=ctx.now)
    when = datetime.fromtimestamp(due, ctx.tz)
    return ToolResult(True, f"Set '{label}' for {say_time(when)} (in {say_duration(due - ctx.now)}).",
                      data={"timer": tid, "due": due})


async def t_note(args: dict, ctx: ToolContext) -> ToolResult:
    work = ctx.work
    if work is None:
        return ToolResult(False, "I can't keep notes right now.")
    text = " ".join(str(args.get("text", "")).split())
    if args.get("op", "save") == "save":
        if len(text) < 3:
            return ToolResult(False, "There was nothing to note.")
        if not accept(ctx.origin):
            return ToolResult(False, "This is a test or unrecognised-origin turn, so I haven't saved that note.")
        nid = await asyncio.to_thread(work.add_note, ctx.speaker, text, now=ctx.now, origin=ctx.origin)
        return ToolResult(True, f"Saved the note: \"{text}\".", data={"note": nid})
    notes = await asyncio.to_thread(work.find_notes, ctx.session, text, k=5)
    if not notes:
        return ToolResult(False, f"No notes match '{text}'." if text else "There are no notes yet.")
    tz = ctx.tz
    return ToolResult(True, " | ".join(
        f"({provenance_label(getattr(n, 'origin', 'unknown'), speaker=n.owner, viewer=ctx.speaker, source=n.source)}"
        f" on {datetime.fromtimestamp(n.ts, tz).strftime('%-d %b %Y')}): {n.text}" for n in notes))


async def t_recall(args: dict, ctx: ToolContext) -> ToolResult:
    """Search what she knows: facts, past talks, notes and remembered sayings, all
    privacy-filtered and labelled with where each came from and when (Phase 5), so
    "how do you know that?" is answered from the record: "you told me on 3 Dec",
    "I researched this on 5 Dec", "from your notes", never a bare assertion."""
    q = " ".join(str(args.get("query", "")).split())
    if not q:
        return ToolResult(False, "Nothing to search for.")
    brain = ctx.brain
    tz = ctx.tz
    out: list[str] = []
    mind = getattr(brain, "mind", None)
    if mind is not None:
        try:
            facts = await asyncio.to_thread(mind.facts.recall, ctx.session, q, k=4, min_score=0.3)
            out += [f"{provenance_label(getattr(f, 'origin', 'unknown'), speaker=f.subject, viewer=ctx.speaker)}"
                    f" on {datetime.fromtimestamp(f.ts, tz).strftime('%-d %b %Y')}: {f.text}" for f in facts]
        except Exception:
            logger.exception("recall facts failed")
        learn = getattr(mind, "learn", None)
        if learn is not None:
            try:
                eps = await asyncio.to_thread(learn.search_episodes, ctx.session, q, k=2)
                out += [f"past talk on {datetime.fromtimestamp(e.started, tz).strftime('%-d %b %Y')}"
                        + ("" if getattr(e, "origin", OWNER) == OWNER else " (source not recorded)")
                        + f": {e.summary}" for e in eps]
            except Exception:
                logger.exception("recall episodes failed")
    if ctx.work is not None:
        notes = await asyncio.to_thread(ctx.work.find_notes, ctx.session, q, k=3)
        out += [f"{provenance_label(getattr(n, 'origin', 'unknown'), speaker=n.owner, viewer=ctx.speaker, source=n.source)}"
                f" on {datetime.fromtimestamp(n.ts, tz).strftime('%-d %b %Y')}: {n.text}" for n in notes]
    try:
        mems = await asyncio.to_thread(brain.store.recall, ctx.session, q, k=4, min_score=0.35)
        out += [f"{provenance_label(getattr(m, 'origin', 'unknown'), speaker=m.speaker, viewer=ctx.speaker)}"
                f" on {datetime.fromtimestamp(m.ts, tz).strftime('%-d %b %Y')}: {as_told(m.text)}"
                for m in mems]
    except Exception:
        logger.exception("recall memories failed")
    if not out:
        return ToolResult(False, f"I have nothing saved about '{q}'.")
    return ToolResult(True, " | ".join(out[:8]))


async def t_lookup(args: dict, ctx: ToolContext) -> ToolResult:
    q = " ".join(str(args.get("query", "")).split())
    kn = ctx.knowledge
    if kn is None or not kn.available:
        return ToolResult(False, "No offline library is set up for me to look things up in.")
    found = await kn.search(q, k=2)
    if not found:
        return ToolResult(False, f"The offline library has nothing on '{q}'.")
    top = found[0]
    text = " ".join(f"[{p.title}, {p.source}] {p.text[:600]}" for p in found)
    return ToolResult(True, text, source=f"{top.title} ({top.source})")


async def t_later(args: dict, ctx: ToolContext) -> ToolResult:
    work = ctx.work
    task = " ".join(str(args.get("task", "")).split())[:300]
    if work is None or len(task) < 6:
        return ToolResult(False, "I couldn't start that in the background.")
    if not accept(ctx.origin):
        return ToolResult(False, "This is a test or unrecognised-origin turn, so I haven't queued that job.")
    jid = work.add_job("research", {"task": task, "participants": list(ctx.session.participants)},
                       owner=ctx.speaker, now=ctx.now, origin=ctx.origin)
    if jid is None:
        return ToolResult(False, "I couldn't start that in the background.")
    try:  # a promise to report back: an open loop until the job finishes (Phase 7)
        work.add_open_loop("follow_up", ctx.speaker, f"Look into: {task}",
                           ref=f"job:{jid}", now=ctx.now)
    except Exception:
        logger.exception("open loop write failed")
    return ToolResult(True, f"Started on it in the background (job {jid}); the answer will come as a notice "
                            f"and be saved as a note.", data={"job": jid})


# ── the registry ─────────────────────────────────────────────────────────

def _obj(props: dict, required: list[str]) -> dict:
    return {"type": "object", "properties": props, "required": required, "additionalProperties": False}


_S = {"type": "string"}


def _task_runner(name: str):
    async def run(args: dict, ctx: ToolContext) -> ToolResult:
        return await t_task(name, args, ctx)
    return run


def registry(ctx: ToolContext) -> list[Tool]:
    """The tools that work right now (a missing service means its tool isn't offered)."""
    from sc.agency import build_tools

    brain = ctx.brain
    tools = [
        Tool("clock", "the time and date now; days until a date; what weekday a date is; a date N days on",
             _obj({"op": {"type": "string", "enum": ["now", "days_until", "weekday", "add_days"]},
                   "date": {"type": "string", "maxLength": 24}, "days": {"type": "integer"}}, ["op"]),
             t_clock, "time"),
        Tool("calc", "exact arithmetic, percentages, tips, splitting a bill (write the sum, e.g. 15% of 80)",
             _obj({"expression": {"type": "string", "maxLength": 120}}, ["expression"]), t_calc, "math"),
        Tool("convert", "convert units (km, mi, kg, lb, c, f, l, cup, ...)",
             _obj({"value": {"type": "number"}, "from": {"type": "string", "maxLength": 16},
                   "to": {"type": "string", "maxLength": 16}}, ["value", "from", "to"]), t_convert, "math"),
    ]
    home = getattr(brain, "home", None)
    if home is not None and home.catalog is not None:
        tools.append(Tool("house_state", "read what is on, off or playing in the house right now",
                          _obj({"what": {"type": "string", "maxLength": 60}}, ["what"]), t_house_state, "house"))
        actions = [t.id for t in build_tools(home.catalog, getattr(brain, 'settings', None))]
        if actions:
            tools.append(Tool("house_do", "change one thing in the house (KEEP's allowed actions only)",
                              _obj({"action": {"type": "string", "enum": actions}}, ["action"]), t_house_do, "house"))
    # Task tools come from the registry (sc/tasks.py): name, purpose and arg
    # schema are the task record's, offered only when the task is registered,
    # enabled, not never-tier, this person may ask, and its executor is
    # available right now (KEEP script in the catalog, Radarr configured).
    reg = task_registry(ctx)
    available = available_tasks(task_context(ctx))
    for task in reg.offered(ctx.speaker):
        if task.name not in available:
            continue
        tools.append(Tool(task.name, task.description, task.args,
                          _task_runner(task.name),
                          "house" if task.name == "speak" else "task"))
    if ctx.work is not None and getattr(brain, "bus", None) is not None:
        tools.append(Tool("timer", "set, list or cancel a timer or reminder",
                          _obj({"op": {"type": "string", "enum": ["set", "list", "cancel"]},
                                "minutes": {"type": "number"}, "at": {"type": "string", "maxLength": 12},
                                "label": {"type": "string", "maxLength": 80}}, ["op"]), t_timer, "task"))
    if ctx.work is not None:
        tools.append(Tool("note", "save a note, or find saved notes",
                          _obj({"op": {"type": "string", "enum": ["save", "find"]},
                                "text": {"type": "string", "maxLength": 300}}, ["op", "text"]), t_note, "task"))
    tools.append(Tool("recall", "search what you know about people and past talks",
                      _obj({"query": {"type": "string", "maxLength": 80}}, ["query"]), t_recall, "memory"))
    if ctx.knowledge is not None and ctx.knowledge.available:
        tools.append(Tool("lookup", "look up facts in the offline library (Wikipedia, the vault)",
                          _obj({"query": {"type": "string", "maxLength": 80}}, ["query"]), t_lookup, "lookup"))
    if ctx.work is not None and ctx.kind != "background":
        tools.append(Tool("later", "start a longer job in the background and report back later",
                          _obj({"task": {"type": "string", "maxLength": 200}}, ["task"]), t_later, "task"))
    return tools


async def run_tool(tool: Tool, args: dict, ctx: ToolContext, *, timeout_s: float = 10.0) -> ToolResult:
    """Run one tool; an exception or a timeout is a failed result, never a crash. One retry on a crash.

    Every execution is one actions row (actor ``tool``, Phase 7) — including
    read-only tools and failures — except a registry task outcome, which the
    registry already logged as actor ``task`` (its result carries the task
    name in ``data``); one execution, one row. Test/unknown origins write
    nothing (sc/selfmodel.py)."""
    def record(res: ToolResult) -> ToolResult:
        if not res.data.get("task"):
            log_action(ctx.work if ctx.work is not None else getattr(ctx.brain, "work", None),
                       actor="tool", person=ctx.speaker,
                       intent=f"{tool.name} {args}", task=tool.name,
                       entity=str(res.data.get("action") or res.data.get("entity") or ""),
                       result=res.text, now=ctx.now, origin=ctx.origin,
                       settings=getattr(ctx.brain, "settings", None))
        return res

    for attempt in (1, 2):
        started = time.monotonic()
        try:
            res = await asyncio.wait_for(tool.run(args, ctx), timeout_s)
            logger.info("tool %s %s -> %s (%.2fs)", tool.name, args, "ok" if res.ok else "failed",
                        time.monotonic() - started)
            return record(res)
        except asyncio.TimeoutError:
            return record(ToolResult(False, f"{tool.name} took too long."))
        except Exception as exc:
            logger.exception("tool %s crashed (attempt %d)", tool.name, attempt)
            if attempt == 2:
                return record(ToolResult(False, f"{tool.name} failed: {type(exc).__name__}."))
    return record(ToolResult(False, f"{tool.name} failed."))
