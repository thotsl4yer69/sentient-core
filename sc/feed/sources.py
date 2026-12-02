"""Fetch and parse sources: RSS 2.0, RSS 1.0 (RDF), Atom, HN, HF papers, Bluesky.

XML is parsed with the standard library after refusing entity declarations, so
a hostile feed can't expand entities or reach external resources. Bodies are
size-capped while streaming. Conditional GET (ETag / Last-Modified) keeps
repeat fetches cheap for the sources that support it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from urllib.parse import quote

import aiohttp

from sc.feed.config import FeedSettings, Source
from sc.feed.text import parse_date, plain

logger = logging.getLogger("sc.feed.sources")

_DOCTYPE = re.compile(rb"<!DOCTYPE[^>\[]*(\[.*?\])?\s*>", re.DOTALL | re.IGNORECASE)


@dataclass
class RawItem:
    url: str
    title: str
    summary: str = ""
    published: float | None = None
    author: str = ""
    extra: str = ""        # e.g. "312 points · 88 comments"


@dataclass
class FetchResult:
    source: Source
    status: str                      # ok | not_modified | error
    items: list[RawItem] = field(default_factory=list)
    etag: str | None = None
    last_modified: str | None = None
    error: str | None = None


class ParseError(ValueError):
    pass


def _local(tag: object) -> str:
    return tag.rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""


def _child(el: ET.Element, *names: str) -> ET.Element | None:
    for c in el:
        if _local(c.tag) in names:
            return c
    return None


def _children(el: ET.Element, name: str) -> list[ET.Element]:
    return [c for c in el if _local(c.tag) == name]


def _text(el: ET.Element | None) -> str:
    if el is None:
        return ""
    # Atom text constructs may carry XHTML children; take all text inside.
    return "".join(el.itertext()).strip()


def safe_xml(data: bytes) -> ET.Element:
    head = data[:4096].lower()
    if b"<!entity" in data.lower() or b"<!element" in head:
        raise ParseError("feed declares entities; refused")
    m = _DOCTYPE.search(data[:8192])
    if m:
        if m.group(1):
            raise ParseError("feed has an internal DTD subset; refused")
        data = data[: m.start()] + data[m.end():]
    try:
        return ET.fromstring(data)
    except ET.ParseError as exc:
        raise ParseError(f"not well-formed XML: {exc}") from None


def parse_feed(data: bytes) -> list[RawItem]:
    root = safe_xml(data)
    kind = _local(root.tag)
    items: list[RawItem] = []
    if kind == "feed":                                   # Atom
        for entry in _children(root, "entry"):
            url = ""
            for link in _children(entry, "link"):
                rel = link.get("rel", "alternate")
                if rel == "alternate" and link.get("href"):
                    url = link.get("href", "")
                    break
            if not url:
                link = _child(entry, "link")
                url = (link.get("href", "") if link is not None else "") or _text(_child(entry, "id"))
            author = _child(entry, "author")
            items.append(RawItem(
                url=url.strip(),
                title=plain(_text(_child(entry, "title")), 300),
                summary=plain(_text(_child(entry, "summary")) or _text(_child(entry, "content"))),
                published=parse_date(_text(_child(entry, "published")) or _text(_child(entry, "updated"))),
                author=_text(_child(author, "name")) if author is not None else "",
            ))
    elif kind in ("rss", "rdf"):                         # RSS 2.0 / RSS 1.0
        if kind == "rss":
            channel = _child(root, "channel")
            entries = _children(channel, "item") if channel is not None else []
        else:
            entries = _children(root, "item")
        for it in entries:
            url = _text(_child(it, "link"))
            guid = _child(it, "guid")
            if not url and guid is not None and guid.get("isPermaLink", "true") != "false":
                url = _text(guid)
            if not url:
                url = it.get("{http://www.w3.org/1999/02/22-rdf-syntax-ns#}about", "")
            desc = _text(_child(it, "description")) or _text(_child(it, "encoded"))
            items.append(RawItem(
                url=url.strip(),
                title=plain(_text(_child(it, "title")), 300),
                summary=plain(desc),
                published=parse_date(_text(_child(it, "pubdate")) or _text(_child(it, "date"))),
                author=_text(_child(it, "creator")) or _text(_child(it, "author")),
            ))
    else:
        raise ParseError(f"unknown feed root <{kind}>")
    return [i for i in items if i.url.startswith(("http://", "https://")) and i.title]


def _json(data: bytes):
    try:
        return json.loads(data)
    except ValueError as exc:
        raise ParseError(f"not JSON: {exc}") from None


def parse_hn(data: bytes) -> list[RawItem]:
    body = _json(data)
    out = []
    for hit in body.get("hits") or []:
        if not isinstance(hit, dict) or not hit.get("title"):
            continue
        oid = hit.get("objectID")
        discuss = f"https://news.ycombinator.com/item?id={oid}" if oid else ""
        url = hit.get("url") or discuss
        if not url:
            continue
        points, comments = hit.get("points") or 0, hit.get("num_comments") or 0
        out.append(RawItem(
            url=url,
            title=plain(str(hit["title"]), 300),
            summary=plain(hit.get("story_text") or ""),
            published=float(hit["created_at_i"]) if isinstance(hit.get("created_at_i"), (int, float))
            else parse_date(hit.get("created_at")),
            author=str(hit.get("author") or ""),
            extra=f"{points} points · {comments} comments on HN" + (f" · {discuss}" if discuss != url else ""),
        ))
    return out


def parse_hf_papers(data: bytes) -> list[RawItem]:
    body = _json(data)
    if not isinstance(body, list):
        raise ParseError("daily_papers: expected a list")
    out = []
    for entry in body:
        if not isinstance(entry, dict):
            continue
        paper = entry.get("paper") if isinstance(entry.get("paper"), dict) else {}
        pid = paper.get("id") or entry.get("id")
        title = paper.get("title") or entry.get("title")
        if not pid or not title:
            continue
        upvotes = paper.get("upvotes")
        out.append(RawItem(
            url=f"https://huggingface.co/papers/{pid}",
            title=plain(str(title), 300),
            summary=plain(paper.get("summary") or entry.get("summary") or ""),
            published=parse_date(entry.get("publishedAt") or paper.get("publishedAt")),
            extra=f"{upvotes} upvotes on HF Papers" if isinstance(upvotes, int) else "",
        ))
    return out


def parse_bsky(data: bytes) -> list[RawItem]:
    body = _json(data)
    out = []
    for entry in body.get("feed") or []:
        if not isinstance(entry, dict) or entry.get("reason"):      # skip reposts
            continue
        post = entry.get("post") or {}
        record = post.get("record") or {}
        author = post.get("author") or {}
        uri, handle, text = post.get("uri", ""), author.get("handle", ""), record.get("text", "")
        if not (uri.startswith("at://") and handle and text):
            continue
        rkey = uri.rsplit("/", 1)[-1]
        link = ""
        embed = post.get("embed") or {}
        external = embed.get("external") if isinstance(embed, dict) else None
        if isinstance(external, dict):
            link = external.get("uri", "")
        title_src = plain(text, 1000)
        out.append(RawItem(
            url=f"https://bsky.app/profile/{handle}/post/{rkey}",
            title=plain(text, 200),
            summary=(title_src + (f" — {plain(external.get('title', ''), 200)}" if isinstance(external, dict)
                                  and external.get("title") else "")),
            published=parse_date(record.get("createdAt") or post.get("indexedAt")),
            author=f"@{handle}",
            extra=f"links {link}" if link else "",
        ))
    return out


PARSERS = {"rss": parse_feed, "hn": parse_hn, "hf_papers": parse_hf_papers, "bsky": parse_bsky}


def source_url(source: Source) -> str:
    if source.kind == "bsky":
        return (f"{source.url.rstrip('/')}/xrpc/app.bsky.feed.getAuthorFeed"
                f"?actor={quote(source.handle, safe='')}&limit=30&filter=posts_no_replies")
    return source.url


class Fetcher:
    def __init__(self, settings: FeedSettings):
        self.settings = settings
        self._session: aiohttp.ClientSession | None = None
        self._sem = asyncio.Semaphore(settings.fetch_concurrency)

    async def _http(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.settings.fetch_timeout_s),
                headers={"User-Agent": self.settings.user_agent,
                         "Accept": "application/rss+xml, application/atom+xml, application/xml, "
                                   "application/json;q=0.9, text/xml;q=0.8, */*;q=0.5"},
            )
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()

    async def fetch(self, source: Source, etag: str | None = None, last_modified: str | None = None) -> FetchResult:
        headers = {}
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified
        async with self._sem:
            try:
                http = await self._http()
                async with http.get(source_url(source), headers=headers, allow_redirects=True,
                                    max_redirects=5) as resp:
                    if resp.status == 304:
                        return FetchResult(source, "not_modified", etag=etag, last_modified=last_modified)
                    if resp.status != 200:
                        return FetchResult(source, "error", error=f"HTTP {resp.status}")
                    declared = resp.content_length
                    if declared is not None and declared > self.settings.max_body_bytes:
                        return FetchResult(source, "error", error=f"body {declared} bytes over cap")
                    chunks, size = [], 0
                    async for chunk in resp.content.iter_chunked(65536):
                        size += len(chunk)
                        if size > self.settings.max_body_bytes:
                            return FetchResult(source, "error", error="body over size cap")
                        chunks.append(chunk)
                    new_etag = resp.headers.get("ETag")
                    new_lm = resp.headers.get("Last-Modified")
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                return FetchResult(source, "error", error=f"{type(exc).__name__}: {str(exc)[:160]}")
        try:
            items = PARSERS[source.kind](b"".join(chunks))
        except ParseError as exc:
            return FetchResult(source, "error", error=str(exc)[:200])
        return FetchResult(source, "ok", items=items[: source.max_items], etag=new_etag, last_modified=new_lm)
