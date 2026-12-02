"""Text helpers: HTML to plain text, canonical URLs, salient tokens, dates."""

from __future__ import annotations

import hashlib
import html
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

_WS = re.compile(r"\s+")
_ARXIV_PREFIX = re.compile(r"^arXiv:\S+\s+Announce Type:\s*\S+\s+Abstract:\s*", re.IGNORECASE)
_TRACKING = re.compile(r"^(utm_.*|fbclid|gclid|mc_cid|mc_eid|ref|ref_src|ocid|cmpid|smid|at_medium|at_campaign)$")


class _Stripper(HTMLParser):
    _BLOCK = frozenset({"p", "br", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote"})
    _SKIP = frozenset({"script", "style", "noscript", "iframe", "svg"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in self._SKIP:
            self._skip += 1
        elif tag in self._BLOCK:
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if tag in self._SKIP and self._skip:
            self._skip -= 1
        elif tag in self._BLOCK:
            self.parts.append(" ")

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def plain(text: str | None, limit: int = 1200) -> str:
    """HTML or plain text → one line of clean text, at most ``limit`` chars."""
    if not text:
        return ""
    if "<" in text and ">" in text:
        stripper = _Stripper()
        try:
            stripper.feed(text)
            stripper.close()
            text = "".join(stripper.parts)
        except (ValueError, AssertionError):  # malformed HTML: fall back to a crude tag strip
            text = re.sub(r"<[^>]*>", " ", text)
    text = html.unescape(text)
    text = _WS.sub(" ", text).strip()
    text = _ARXIV_PREFIX.sub("", text)
    if len(text) > limit:
        cut = text[:limit].rsplit(" ", 1)[0]
        text = cut.rstrip(",;:-") + "…"
    return text


def canonical_url(url: str) -> str:
    """Lowercase scheme/host, drop fragments, tracking parameters and a trailing slash."""
    url = (url or "").strip()
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return url
    host = parts.netloc.lower()
    host = host.removeprefix("www.")
    query = urlencode([(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if not _TRACKING.match(k)])
    path = parts.path or "/"
    if len(path) > 1 and path.endswith("/"):
        path = path[:-1]
    return urlunsplit(("https" if parts.scheme in ("http", "https") else parts.scheme, host, path, query, ""))


def url_hash(url: str) -> str:
    return hashlib.sha256(canonical_url(url).encode("utf-8")).hexdigest()[:32]


def _words(text: str) -> frozenset[str]:
    return frozenset(text.split())


_STOP = _words(
    "the a an of to in on for and with by from at as is are was were be its it this that new says said "
    "after over into out up about more than will has have how why what who when your our their his her "
    "not but or can could would should may might just now get gets got amid"
)
_TOKEN = re.compile(r"[a-z0-9][a-z0-9.\-]*")


def salient_tokens(text: str) -> frozenset[str]:
    """Lowercased content words and anything with a digit (versions, sizes, money)."""
    text = (text or "").lower().replace("$", " ").replace("bn ", " billion ")
    out = set()
    for tok in _TOKEN.findall(text):
        tok = tok.strip(".-")
        if not tok or tok in _STOP:
            continue
        if len(tok) >= 3 or any(c.isdigit() for c in tok):
            out.add(tok)
    return frozenset(out)


def overlap(a: frozenset[str], b: frozenset[str]) -> float:
    """Overlap coefficient |a∩b| / min(|a|,|b|) in [0, 1]."""
    if not a or not b:
        return 0.0
    return len(a & b) / min(len(a), len(b))


_ISO = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2})(?:\.(\d+))?)?)?\s*(Z|[+-]\d{2}:?\d{2})?$"
)


def parse_date(value: str | None) -> float | None:
    """RFC 822 (RSS) or ISO 8601 (Atom, JSON APIs) → epoch seconds, or None."""
    if not value:
        return None
    value = value.strip()
    m = _ISO.match(value)
    if m:
        y, mo, d, hh, mm, ss, frac, tz = m.groups()
        try:
            dt = datetime(int(y), int(mo), int(d), int(hh or 0), int(mm or 0), int(ss or 0),
                          int((frac or "0")[:6].ljust(6, "0")))
        except ValueError:
            return None
        if tz and tz != "Z":
            sign = 1 if tz[0] == "+" else -1
            digits = tz[1:].replace(":", "")
            offset = sign * (int(digits[:2]) * 3600 + int(digits[2:4]) * 60)
            return dt.replace(tzinfo=timezone.utc).timestamp() - offset
        return dt.replace(tzinfo=timezone.utc).timestamp()
    try:
        dt = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9_]+", "_", (text or "").lower()).strip("_")[:32] or "feed"
