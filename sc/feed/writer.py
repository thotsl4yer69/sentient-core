"""Turn a story into a post, with the local model or without it.

The model only rephrases: it gets the source titles and excerpts and must
answer in a JSON shape that llama-server enforces with a grammar. Then every
number and every capitalised name in the post must appear in the sources, or
the post is thrown away and the source headline is used instead. The
"skeptic" reply gets the same check and is simply dropped if it fails.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path

import aiohttp

from sc.feed.config import Account
from sc.feed.store import ItemRow
from sc.feed.text import overlap, salient_tokens

logger = logging.getLogger("sc.feed.writer")

POST_MAX = 280
SKEPTIC_MAX = 200
MAX_SOURCES_IN_PROMPT = 5
EXCERPT_CHARS = 420

POST_SCHEMA = {
    "type": "object",
    "properties": {
        "post": {"type": "string", "minLength": 10, "maxLength": POST_MAX},
        "skeptic": {"type": "string", "maxLength": SKEPTIC_MAX},
    },
    "required": ["post", "skeptic"],
    "additionalProperties": False,
}

# Capitalised words that may appear in a post without being in the sources.
def _words(text: str) -> frozenset[str]:
    return frozenset(text.split())


_ALLOWED_CAPS = _words("""
i a an the this that these those it its he she they we you there here what why how when who which
update breaking new report reports reportedly according per via
ai us usa uk eu un uae api apis gpu gpus cpu llm llms ceo cto ml open source
monday tuesday wednesday thursday friday saturday sunday today yesterday tomorrow
january february march april may june july august september october november december
but and or so if after before while also still now not no yes one two three
""")
_NUM = re.compile(r"\d+(?:[.,]\d+)*")
_CAP = re.compile(r"\b[A-Z][A-Za-z0-9]*(?:[-'’][A-Za-z0-9]+)*\b")
_URL = re.compile(r"https?://\S+")
_SENT_START = re.compile(r"(?:^|[.!?:]\s+|\n)[\"'“‘(]*([A-Z][A-Za-z0-9'’-]*)")


@dataclass
class Written:
    text: str
    skeptic: str
    via: str            # llm | title
    reason: str = ""    # why it fell back, for the log


def _norm_num(n: str) -> str:
    return n.replace(",", "").rstrip(".")


def ungrounded(text: str, sources: str) -> list[str]:
    """Numbers and capitalised names in ``text`` that ``sources`` doesn't contain."""
    src_lower = sources.lower()
    src_nums = {_norm_num(n) for n in _NUM.findall(sources)}
    missing: list[str] = []
    for n in _NUM.findall(text):
        if _norm_num(n) not in src_nums:
            missing.append(n)
    starts = {m.group(1) for m in _SENT_START.finditer(text)}
    for word in _CAP.findall(text):
        low = word.lower()
        if low in _ALLOWED_CAPS:
            continue
        if word in starts and word.lower() in _COMMON_WORDS:
            continue
        stem = low[:-2] if low.endswith(("'s", "’s")) else low
        if re.search(r"(?<![a-z0-9])" + re.escape(stem), src_lower) is None:
            missing.append(word)
    return missing


# Ordinary words that are capitalised only because they start a sentence.
_COMMON_WORDS = _words("""
researchers scientists officials police experts users developers company companies government
new big major first latest early late more most some many several few all every no
open researchers' model models paper study team startup startups people analysts investors
only just single one nothing unclear claims claimed result results benchmark benchmarks number numbers
figure figures detail details source sources article press release announcement data code weights
independent independently early preliminary unverified self-reported however although though yet
as while there here it its this these those the what why how when who which and but so also still
""")


def clean_post(text: str, limit: int) -> str:
    text = _URL.sub("", text or "")
    text = re.sub(r"#\w+", "", text)
    text = re.sub(r"\s+", " ", text).strip().strip('"').strip()
    if len(text) > limit:
        cut = text[: limit - 1].rsplit(" ", 1)[0].rstrip(",;:-")
        text = cut + "…"
    return text


# Split after . ! ? … (optionally followed by a closing quote/bracket) + whitespace,
# so decimals ("7.1") and versions ("v0.12") stay inside their sentence.
_SPLIT = re.compile(r"(?<=[.!?…])\s+|(?<=[.!?…][\"'’”)])\s+")
_ENDS = (".", "!", "?", "…", '"', "'", "’", "”", ")")
# A skeptic reply has to point at a reason for doubt, not restate the news.
_DOUBT = re.compile(
    r"\b(only|single|one outlet|one source|self[- ]reported|own (?:testing|benchmark|tests|numbers|data)|"
    r"unverified|not (?:yet )?(?:independently|verified|confirmed|peer[- ]reviewed|released|available|public)|"
    r"no (?:code|weights|data|paper|details|independent|evidence|confirmation|benchmarks?)|unnamed|anonymous|"
    r"press release|claims?|claimed|according to|forecast|prediction|predicts?|preliminary|early|unclear|"
    r"yet to|alleged|reportedly|rumou?r|may|might|could|preprint|marketing|sponsored)\b",
    re.IGNORECASE)


def tidy_sentences(text: str, *, min_len: int = 40) -> str:
    """Drop a cut-off last sentence and sentences that repeat an earlier one."""
    sentences = [part.strip() for part in _SPLIT.split(text.strip()) if part.strip()]
    if not sentences:
        return text
    if len(sentences) > 1 and not sentences[-1].endswith(_ENDS):
        sentences = sentences[:-1]
    kept: list[str] = []
    seen: list[frozenset[str]] = []
    for sent in sentences:
        toks = salient_tokens(sent)
        if any(overlap(toks, prev) >= 0.75 for prev in seen):
            continue
        kept.append(sent)
        seen.append(toks)
    out = " ".join(kept)
    return out if len(out) >= min_len or len(out) == len(text.strip()) else text


def skeptic_ok(skeptic: str, post: str, sources: str) -> bool:
    if len(skeptic) < 12 or not skeptic.endswith(_ENDS) or not _DOUBT.search(skeptic):
        return False
    if overlap(salient_tokens(skeptic), salient_tokens(post)) >= 0.8:
        return False                       # restates the post
    return not ungrounded(skeptic, sources)


def title_post(item: ItemRow) -> str:
    return clean_post(item.title, POST_MAX)


def source_block(items: list[ItemRow]) -> str:
    chosen: list[ItemRow] = []
    seen: set[str] = set()
    for it in sorted(items, key=lambda i: i.published, reverse=True):
        if it.source in seen:
            continue
        seen.add(it.source)
        chosen.append(it)
        if len(chosen) >= MAX_SOURCES_IN_PROMPT:
            break
    lines = []
    for n, it in enumerate(chosen, 1):
        excerpt = it.summary[:EXCERPT_CHARS]
        extra = f" ({it.extra.split(' · http')[0]})" if it.extra else ""
        lines.append(f"[{n}] {it.source}: {it.title}{extra}\n{excerpt}".strip())
    return "\n\n".join(lines)


def build_messages(account: Account, items: list[ItemRow], *, previous: str | None, n_sources: int) -> list[dict]:
    rules = (
        f"You write posts for a private news timeline as the account \"{account.name}\". Style: {account.voice}.\n"
        "Rules:\n"
        "- Use only facts stated in SOURCES. Never add names, numbers, dates, places or claims that are not there.\n"
        "- post: one or two plain sentences, under 240 characters. No hashtags, links or emojis. Don't start with "
        "\"BREAKING\".\n"
        "- skeptic: one short sentence naming a concrete reason for doubt that you can see in SOURCES (only one "
        "outlet, self-reported results, no code or weights, unnamed sources, a press release, a forecast). If there "
        "is none, use an empty string.\n"
        "Answer with JSON only."
    )
    sources = source_block(items)
    if previous:
        task = (f"Earlier post on this story:\n{previous}\n\nWrite an UPDATE post that says only what is new in "
                f"SOURCES compared with the earlier post. {n_sources} outlets now cover it.")
    else:
        task = f"Write the post. {n_sources} outlet(s) cover this story."
    return [{"role": "system", "content": rules},
            {"role": "user", "content": f"SOURCES:\n{sources}\n\n{task}"}]


class CoreClient:
    """sc-core's background lane. Returns None when the model can't be used."""

    def __init__(self, base_url: str, token: str | None, *, timeout_s: float):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout_s = timeout_s
        self._session: aiohttp.ClientSession | None = None

    @classmethod
    def from_file(cls, base_url: str, token_file: Path, *, timeout_s: float) -> CoreClient:
        token = None
        try:
            token = token_file.read_text(encoding="utf-8").strip() or None
        except OSError as exc:
            logger.warning("no sc-core token (%s): posts will use source headlines", exc)
        return cls(base_url, token, timeout_s=timeout_s)

    @property
    def enabled(self) -> bool:
        return bool(self.token)

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()

    async def complete(self, messages: list[dict], *, schema: dict, max_tokens: int,
                       temperature: float) -> tuple[str | None, str]:
        """``(text, status)``; text is None on any failure, status says why."""
        if not self.token:
            return None, "no_token"
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self.timeout_s, connect=5))
        try:
            async with self._session.post(
                f"{self.base_url}/v1/background/completions",
                json={"messages": messages, "json_schema": schema, "max_tokens": max_tokens,
                      "temperature": temperature},
                headers={"Authorization": f"Bearer {self.token}"},
            ) as r:
                body = await r.json(content_type=None)
                if r.status != 200:
                    code = (body.get("error") or {}).get("code") if isinstance(body, dict) else None
                    return None, f"http_{r.status}:{code or '?'}"
                return str(body.get("text", "")), "ok"
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            return None, f"unreachable:{type(exc).__name__}"


class Writer:
    def __init__(self, core: CoreClient | None, *, temperature: float = 0.3, skeptic: bool = True):
        self.core = core
        self.temperature = temperature
        self.skeptic = skeptic

    async def write(self, account: Account, items: list[ItemRow], *, previous: str | None,
                    n_sources: int, use_llm: bool = True) -> Written:
        head = max(items, key=lambda i: i.published)
        fallback = Written(title_post(head), "", "title")
        if not (use_llm and self.core is not None and self.core.enabled):
            fallback.reason = "llm_off"
            return fallback
        messages = build_messages(account, items, previous=previous, n_sources=n_sources)
        raw, status = await self.core.complete(messages, schema=POST_SCHEMA, max_tokens=220,
                                               temperature=self.temperature)
        if raw is None:
            fallback.reason = status
            return fallback
        try:
            data = json.loads(raw)
            post = tidy_sentences(clean_post(str(data["post"]), POST_MAX))
            skeptic = tidy_sentences(clean_post(str(data.get("skeptic") or ""), SKEPTIC_MAX), min_len=12)
        except (ValueError, KeyError, TypeError):
            fallback.reason = "bad_json"
            return fallback
        sources_text = "\n".join(f"{i.source} {i.title} {i.summary} {i.extra}" for i in items)
        bad = ungrounded(post, sources_text)
        if len(post) < 10 or bad or not post.endswith(_ENDS):
            fallback.reason = (f"ungrounded:{','.join(bad[:5])}" if bad
                               else "too_short" if len(post) < 10 else "cut_off")
            logger.info("post for story rejected (%s): %r", fallback.reason, post[:120])
            return fallback
        if skeptic and not (self.skeptic and skeptic_ok(skeptic, post, sources_text)):
            skeptic = ""
        return Written(post, skeptic, "llm")
