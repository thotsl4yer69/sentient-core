"""Push a breaking story to a self-hosted ntfy topic. Optional; never raises."""

from __future__ import annotations

import asyncio
import logging

import aiohttp

logger = logging.getLogger("sc.feed.notify")


class Notifier:
    def __init__(self, url: str):
        self.url = url
        self.sent = 0

    @property
    def enabled(self) -> bool:
        return bool(self.url)

    async def breaking(self, *, account: str, text: str, link: str, n_sources: int) -> bool:
        if not self.url:
            return False
        headers = {
            "Title": f"Breaking · {n_sources} sources · @{account}"[:120],
            "Tags": "rotating_light",
            "Priority": "high",
        }
        if link.startswith(("http://", "https://")):
            headers["Click"] = link
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as http, \
                    http.post(self.url, data=text.encode("utf-8"), headers=headers) as r:
                if r.status >= 300:
                    logger.warning("ntfy returned HTTP %d", r.status)
                    return False
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            logger.warning("ntfy unreachable: %s", exc)
            return False
        self.sent += 1
        return True
