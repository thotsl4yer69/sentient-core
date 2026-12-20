"""Build the prompt for one turn: persona, truthful capabilities, time, memories, history.

The persona text comes first and is identical across turns, so llama-server's
prompt cache (``cache_prompt``) reuses its KV state; only the short context
block after it changes per turn.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from sc.memory import Memory, Message, Session
from sc.memory_gate import OWNER, as_told, provenance_label

VOICE_RULES = (
    "This is a spoken conversation. Reply in one to three short sentences that sound "
    "natural read aloud. No lists, markdown, emoji, URLs or stage directions. "
    "Say numbers and times the way a person would."
)
CHAT_RULES = "This is a typed chat. Keep replies tight; use short paragraphs or a short list only when it helps."


@dataclass(frozen=True)
class Capabilities:
    voice: bool
    memory: bool = True
    home: bool = False     # KEEP's house through Home Assistant (sc/home.py)
    senses: bool = False   # camera detections and radio (sc/senses.py)
    speak: bool = False    # speak through house speakers by room (sc/speak.py; script in catalog)
    requests: bool = False  # download movie/TV via Radarr/Sonarr (sc/requests.py; keys configured)
    # Presence (Phase 6): True = KEEP publishes who is home and this
    # conversation may see it; False = house connected but presence not
    # published (she must say she doesn't know); None = no house / not shown
    # to this conversation, so neither claim is made.
    presence: bool | None = None
    tools: tuple[str, ...] = ()  # the harness's tools (sc/tools.py) offered right now
    # Task capabilities generated from the registry (sc/tasks.py): phrases for
    # tasks that are registered, enabled, for this person and available now,
    # plus honest cannot phrases for registered tasks that aren't. When
    # tasks is not None it replaces the speak/requests phrases above, so she
    # only ever claims what the registry says she can do.
    tasks: tuple[str, ...] | None = None
    tasks_cannot: tuple[str, ...] = ()

    def describe(self) -> str:
        can = ["hold a conversation and keep context within it"]
        if self.memory:
            can.append("remember what people tell you across conversations and recall it later")
        if self.voice:
            can.append("listen and speak through the speakerphone")
        if self.home:
            can.append("control the house through KEEP (its scenes, House Mode, media players and lights)")
        if self.tasks is not None:
            can.extend(self.tasks)
        else:
            if self.speak:
                can.append("speak a message through the house speakers by room when someone asks "
                           "(for example, tell the lounge dinner's ready)")
            if self.requests:
                can.append("download movies and TV shows for Jack through Radarr/Sonarr, always "
                           "confirming the exact title and year first, then watch the download and "
                           "announce when it is ready")
        if self.senses:
            can.append("see what the camera has detected and what the radio receiver has picked up "
                       "(summarised below; you can't look at pictures)")
        if self.presence:
            can.append("tell who is home from Home Assistant's presence (under 'Right now')")
        names = {"clock": "check the date and time exactly", "calc": "do exact arithmetic", "convert": "convert units",
                 "timer": "set timers and reminders", "note": "keep notes", "recall": "search what you've been told",
                 "lookup": "look things up in an offline library", "later": "work on longer jobs in the background",
                 "speak": "speak a message through a house speaker by room",
                 "request_media": "request a movie/TV download (confirmed with Jack first)",
                 "shopping_add": "add items to the shopping list",
                 "bins_reminder": "speak the bins reminder through a house speaker",
                 "tapline_routine": "run a Tapline routine by name"}
        extra = [names[t] for t in self.tools if t in names]
        if extra:
            can.append("use tools to " + ", ".join(extra) + " (the code runs them before you reply; what they "
                       "found is under 'What you found just now')")
        cannot = []
        if not self.senses:
            cannot.append("see cameras or sensors (none are connected to you right now)")
        if self.presence is False:
            cannot.append("tell who is home (Home Assistant doesn't publish presence to you yet; "
                          "say you don't know, never guess from House Mode)")
        cannot.append("run commands or change settings on computers" if self.home
                      else "run commands, change settings or control devices")
        if self.tasks is not None:
            cannot.extend(self.tasks_cannot)
        else:
            if self.home and not self.speak:
                cannot.append("speak through the house speakers (that isn't set up in Home Assistant yet)")
            if not self.requests:
                cannot.append("download movies or shows (Radarr/Sonarr requests aren't set up yet)")
        cannot.append("browse the internet")
        return (
            "What you can do right now: " + "; ".join(can) + ".\n"
            "What you cannot do right now: " + "; ".join(cannot) + "."
        )


def load_persona(path: Path) -> str:
    text = Path(path).read_text(encoding="utf-8").strip()
    if not text:
        raise ValueError(f"persona file {path} is empty")
    return text


def _when(ts: float, tz: ZoneInfo, now: float) -> str:
    dt = datetime.fromtimestamp(ts, tz)
    days = (now - ts) / 86400.0
    if days < 1 and datetime.fromtimestamp(now, tz).date() == dt.date():
        return "earlier today"
    if days < 2:
        return "yesterday"
    if days < 14:
        return f"{int(days)} days ago"
    return dt.strftime("%-d %b %Y")


def build_messages(
    *,
    persona: str,
    assistant_name: str,
    capabilities: Capabilities,
    session: Session,
    speaker: str,
    kind: str,
    memories: list[Memory],
    history: list[dict[str, str]],
    user_text: str,
    timezone: str,
    now: float | None = None,
    context: list[str] | None = None,
    presence: str | None = None,   # who is home, one line (sc/home.py render_presence)
) -> list[dict[str, str]]:
    now = time.time() if now is None else now
    tz = ZoneInfo(timezone)
    local = datetime.fromtimestamp(now, tz)
    present = ", ".join(p.capitalize() for p in session.participants)
    lines = [
        persona,
        "",
        "## Right now",
        capabilities.describe(),
        f"Local time: {local.strftime('%A %-d %B %Y, %-I:%M %p')} ({local.tzname()}).",
        f"People in this conversation: {present}. The latest message is from {speaker.capitalize()}.",
    ]
    if presence:
        lines.append(presence)
    lines.append(VOICE_RULES if kind == "voice" else CHAT_RULES)
    for block in context or []:
        if block:
            lines.append("")
            lines.append(block)
    if memories:
        lines.append("")
        lines.append("## Things you remember (with where each came from; may be out of date)")
        for m in sorted(memories, key=lambda m: m.ts):
            origin = getattr(m, "origin", OWNER)
            if origin == OWNER:
                lines.append(f"- {_when(m.ts, tz, now)}, {m.speaker.capitalize()} said: \"{as_told(m.text)}\"")
            else:
                label = provenance_label(origin, speaker=m.speaker, viewer=speaker)
                lines.append(f"- {_when(m.ts, tz, now)}, {label}: \"{as_told(m.text)}\"")
        lines.append("Use these only if they're relevant. Don't recite them unprompted.")
    messages = [{"role": "system", "content": "\n".join(lines)}]
    for item in history:
        role = item["role"]
        if role not in ("user", "assistant"):
            continue
        content = item["content"]
        messages.append({"role": role, "content": content})
    messages.append({"role": "user", "content": user_text})
    return messages


def history_from_log(log: list[Message], session: Session) -> list[dict[str, str]]:
    """Server-side history; in multi-person sessions user lines carry the speaker."""
    multi = len(session.participants) > 1
    out = []
    for m in log:
        content = f"{m.speaker.capitalize()}: {m.content}" if (multi and m.role == "user") else m.content
        out.append({"role": m.role, "content": content})
    return out
