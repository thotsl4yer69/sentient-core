"""One feed cycle: fetch → dedupe → embed → cluster → write posts → flag breaking → prune."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import asdict, dataclass, field
from typing import Protocol

import numpy as np

from sc.feed import rank
from sc.feed.cluster import best_match, merge
from sc.feed.config import FeedSettings, Source
from sc.feed.notify import Notifier
from sc.feed.sources import Fetcher, FetchResult
from sc.feed.store import ActiveStory, FeedStore
from sc.feed.text import url_hash
from sc.feed.writer import Writer

logger = logging.getLogger("sc.feed.pipeline")


class Encoder(Protocol):
    def encode(self, text: str) -> np.ndarray: ...


@dataclass
class CycleStats:
    started: float = 0.0
    seconds: float = 0.0
    sources_due: int = 0
    fetched_ok: int = 0
    not_modified: int = 0
    errors: dict[str, str] = field(default_factory=dict)
    new_items: int = 0
    new_stories: int = 0
    posts_llm: int = 0
    posts_title: int = 0
    updates: int = 0
    llm_fallbacks: dict[str, int] = field(default_factory=dict)
    breaking: int = 0
    pruned_stories: int = 0


class Pipeline:
    def __init__(self, settings: FeedSettings, store: FeedStore, encoder: Encoder, fetcher: Fetcher,
                 writer: Writer, notifier: Notifier, *, clock=time.time):
        self.settings = settings
        self.store = store
        self.encoder = encoder
        self.fetcher = fetcher
        self.writer = writer
        self.notifier = notifier
        self.clock = clock
        self._lock = asyncio.Lock()

    # ── scheduling ────────────────────────────────────────────────────────
    def due(self, source: Source, state: dict, now: float) -> bool:
        if not source.enabled:
            return False
        fails, last = state.get("fails") or 0, state.get("last_attempt")
        if fails == 0 or last is None:
            return True
        wait = min(self.settings.cycle_s * (2 ** (fails - 1)), self.settings.failure_backoff_max_s)
        return now - last >= wait * 0.9

    async def cycle(self) -> CycleStats:
        async with self._lock:
            return await self._cycle()

    async def _cycle(self) -> CycleStats:
        s = self.settings
        stats = CycleStats(started=self.clock())
        t0 = time.monotonic()
        now = stats.started

        states = {src.name: await asyncio.to_thread(self.store.source_state, src.name) for src in s.sources}
        due = [src for src in s.sources if self.due(src, states[src.name], now)]
        stats.sources_due = len(due)
        results: list[FetchResult] = await asyncio.gather(*(
            self.fetcher.fetch(src, states[src.name]["etag"], states[src.name]["last_modified"]) for src in due))

        touched: set[int] = set()
        for res in results:
            if res.status == "error":
                stats.errors[res.source.name] = res.error or "error"
                logger.warning("source %s failed: %s", res.source.name, res.error)
                await asyncio.to_thread(self.store.record_fetch, res.source.name, now=now, ok=False, error=res.error)
                continue
            if res.status == "not_modified":
                stats.not_modified += 1
                await asyncio.to_thread(self.store.record_fetch, res.source.name, now=now, ok=True,
                                        etag=res.etag, last_modified=res.last_modified)
                continue
            stats.fetched_ok += 1
            added = await self._ingest(res, now, stats, touched)
            await asyncio.to_thread(self.store.record_fetch, res.source.name, now=now, ok=True, etag=res.etag,
                                    last_modified=res.last_modified, new_items=added)

        await self._write(now, stats)
        await self._breaking(touched, now, stats)
        stats.pruned_stories = await asyncio.to_thread(self.store.prune, now - s.retention_days * 86400)
        stats.seconds = round(time.monotonic() - t0, 2)
        await asyncio.to_thread(self.store.set_meta, "last_cycle", asdict(stats))
        logger.info("cycle: %d due, %d ok, %d not-modified, %d errors, %d new items, %d new stories, "
                    "%d llm posts, %d title posts, %d updates, %d breaking, %.1fs",
                    stats.sources_due, stats.fetched_ok, stats.not_modified, len(stats.errors), stats.new_items,
                    stats.new_stories, stats.posts_llm, stats.posts_title, stats.updates, stats.breaking,
                    stats.seconds)
        return stats

    # ── ingest and cluster ────────────────────────────────────────────────
    async def _ingest(self, res: FetchResult, now: float, stats: CycleStats, touched: set[int]) -> int:
        s = self.settings
        oldest = now - s.item_max_age_h * 3600
        batch: dict[str, dict] = {}
        for raw in res.items:
            published = raw.published if raw.published is not None else now
            published = min(published, now)
            if published < oldest:
                continue
            h = url_hash(raw.url)
            if h in batch:
                continue
            batch[h] = {"url_hash": h, "url": raw.url, "title": raw.title, "summary": raw.summary,
                        "extra": raw.extra, "author": raw.author, "source": res.source.name,
                        "account": res.source.account, "published": published}
        if not batch:
            return 0
        known = await asyncio.to_thread(self.store.known_hashes, list(batch))
        fresh = sorted((v for k, v in batch.items() if k not in known), key=lambda v: v["published"])
        if not fresh:
            return 0
        vectors = await asyncio.to_thread(
            lambda: [self.encoder.encode(f"{it['title']}. {it['summary'][:200]}") for it in fresh])
        stories = await asyncio.to_thread(self.store.active_stories, now - s.story_window_h * 3600)
        for item, vec in zip(fresh, vectors):
            match = best_match(vec, item["title"], stories, threshold=s.cluster_threshold,
                               token_weight=s.cluster_token_weight)
            if match.index is None:
                _, story_id = await asyncio.to_thread(self.store.add_item_new_story, item, vec, now)
                stories.append(ActiveStory(story_id, np.asarray(vec, dtype=np.float32), 1, item["title"]))
                stats.new_stories += 1
            else:
                st = stories[match.index]
                st.centroid = merge(st.centroid, st.n_items, vec)
                st.n_items += 1
                story_id = st.id
                await asyncio.to_thread(self.store.add_item_to_story, item, vec, story_id, st.centroid, now)
            touched.add(story_id)
            stats.new_items += 1
        return len(fresh)

    # ── posts ─────────────────────────────────────────────────────────────
    async def _write(self, now: float, stats: CycleStats) -> None:
        s = self.settings
        cands = await asyncio.to_thread(self.store.stories_to_write, now - s.story_window_h * 3600,
                                        s.update_new_sources)
        cands.sort(key=lambda c: rank.score(now=now, newest=c["newest"] or now, n_sources=c["n_sources"],
                                            weight=1.0, breaking=c["breaking_at"] is not None, centroid=None,
                                            pref=None, half_life_h=s.half_life_h).total, reverse=True)
        deadline = time.monotonic() + s.write_budget_s
        llm_left = s.max_posts_per_cycle if s.write_with_llm else 0
        for c in cands:
            last = await asyncio.to_thread(self.store.last_post, c["id"])
            kind = "update" if last else "post"
            recent = await asyncio.to_thread(self.store.sources_since, c["id"], now - s.breaking_window_h * 3600)
            urgent = recent >= s.breaking_sources
            use_llm = llm_left > 0 and time.monotonic() < deadline
            if not use_llm:
                if kind == "update":
                    continue                                  # an update can wait for the model
                age_h = (now - (c["newest"] or now)) / 3600
                if age_h < s.title_backlog_after_h and not urgent and s.write_with_llm:
                    continue                                  # fresh: wait a cycle for a written post
            items = await asyncio.to_thread(self.store.story_items, c["id"])
            if not items:
                continue
            account = last["account"] if last else items[0].account
            written = await self.writer.write(s.account(account), items, previous=last["text"] if last else None,
                                              n_sources=c["n_sources"], use_llm=use_llm)
            if use_llm:
                llm_left -= 1
                if written.via == "title":
                    key = written.reason.split(":")[0]
                    stats.llm_fallbacks[key] = stats.llm_fallbacks.get(key, 0) + 1
            newest = max(items, key=lambda i: i.published)
            ts = now if kind == "update" else min(now, newest.published)
            await asyncio.to_thread(
                self.store.add_post, story_id=c["id"], kind=kind, account=account, text=written.text,
                skeptic=written.skeptic, via=written.via, item_id=newest.id, n_sources=c["n_sources"],
                breaking=c["breaking_at"] is not None, ts=ts, now=now)
            if kind == "update":
                stats.updates += 1
            if written.via == "llm":
                stats.posts_llm += 1
            else:
                stats.posts_title += 1

    async def _breaking(self, touched: set[int], now: float, stats: CycleStats) -> None:
        s = self.settings
        for story_id in sorted(touched):
            recent = await asyncio.to_thread(self.store.sources_since, story_id, now - s.breaking_window_h * 3600)
            if recent < s.breaking_sources:
                continue
            last = await asyncio.to_thread(self.store.last_post, story_id)
            if last is None:
                continue                                      # flagged once it has a post
            if not await asyncio.to_thread(self.store.mark_breaking, story_id, now):
                continue
            stats.breaking += 1
            items = await asyncio.to_thread(self.store.story_items, story_id)
            link = max(items, key=lambda i: i.published).url if items else ""
            await self.notifier.breaking(account=last["account"], text=last["text"], link=link, n_sources=recent)
