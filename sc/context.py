"""Keeping the prompt inside the model's context (4096 tokens on the Orin).

The reply needs room too, so the budget is ``llm_ctx - max_tokens - margin``. Tokens are estimated from
characters (about 3.5 per token for English with Qwen's tokenizer; deliberately on the safe side). When
the prompt is too long, the oldest history goes first (the last two exchanges always stay; older talk is
covered by the talk summary), then the least important context blocks, then the remembered sayings.
The persona, the "right now" lines, the house, "just now" notes, what the tools found
and the "nothing saved answers this" unknown-gate block never go: trimming that last
one under prompt pressure is exactly how she would invent a dentist (Phase 5).
"""

from __future__ import annotations

from dataclasses import dataclass

CHARS_PER_TOKEN = 3.5
MARGIN = 96


def tokens(text: str) -> int:
    return int(len(text) / CHARS_PER_TOKEN) + 4


def messages_tokens(messages: list[dict[str, str]]) -> int:
    return sum(tokens(m.get("content", "")) for m in messages)


@dataclass
class Fitted:
    history: list[dict[str, str]]
    context: list[str | None]
    memories: list
    dropped: dict[str, int]


# Lower number = dropped first. Blocks are recognised by their heading.
# The earlier-today actions block (Phase 7) drops before everything else: it is
# continuity colour for owner-alone turns, never worth the current turn's room.
_PRIORITY = [("## Earlier today you did", 0), ("## Earlier conversations", 1),
             ("## Facts that may be relevant", 2), ("## Earlier in this talk", 3),
             ("## Lessons from", 4), ("## What you know about", 4), ("## Your own notes", 5),
             # Senses (Phase 6): the full block, or the one quiet "Senses:" line.
             ("## What your senses", 6), ("Senses:", 6)]
_KEEP = ("## The house", "## Just now", "## What you found", "## Nothing saved answers this")


def _rank(block: str) -> int:
    for head, rank in _PRIORITY:
        if block.startswith(head):
            return rank
    return 7


def fit(*, fixed_chars: int, history: list[dict[str, str]], context: list[str | None], memories: list,
        budget_tokens: int, keep_turns: int = 2) -> Fitted:
    """Trim history, context blocks and memories until the estimate fits ``budget_tokens``.
    ``fixed_chars`` is everything that always goes (persona, rules, the latest message)."""
    history = list(history)
    context = list(context)
    memories = list(memories)
    dropped = {"history": 0, "blocks": 0, "memories": 0}

    def total() -> int:
        return (tokens("x" * fixed_chars) + sum(tokens(m["content"]) for m in history)
                + sum(tokens(b) for b in context if b) + sum(tokens(getattr(m, "text", str(m))) + 12 for m in memories))

    while total() > budget_tokens and len(history) > 2 * keep_turns:
        history = history[2:] if len(history) >= 2 else []
        dropped["history"] += 1
    droppable = sorted((i for i, b in enumerate(context) if b and not b.startswith(_KEEP)),
                       key=lambda i: _rank(context[i]))
    for i in droppable:
        if total() <= budget_tokens:
            break
        context[i] = None
        dropped["blocks"] += 1
    while total() > budget_tokens and memories:
        memories.pop()  # recall returns best first, so the weakest goes
        dropped["memories"] += 1
    while total() > budget_tokens and history:
        history = history[2:]
        dropped["history"] += 1
    return Fitted(history, context, memories, dropped)
