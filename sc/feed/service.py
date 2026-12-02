"""sc-feed entry point: ``python -m sc.feed``.

Runs the fetch cycle on a timer (or when the PWA asks) and serves the PWA and
API. Exits 78 (EX_CONFIG) on a bad config, token file or missing MiniLM model
so systemd doesn't restart-loop on it.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys

import uvicorn

from sc.auth import load_tokens
from sc.embed import MiniLMEncoder
from sc.feed.config import FeedSettings, load_feed_settings
from sc.feed.notify import Notifier
from sc.feed.pipeline import Pipeline
from sc.feed.sources import Fetcher
from sc.feed.store import FeedStore
from sc.feed.web import create_app
from sc.feed.writer import CoreClient, Writer

logger = logging.getLogger("sc.feed")
FIRST_CYCLE_DELAY_S = 20.0


async def cycle_loop(pipeline: Pipeline, settings: FeedSettings, refresh: asyncio.Event, stop: asyncio.Event,
                     *, first_delay: float = FIRST_CYCLE_DELAY_S) -> None:
    delay = first_delay
    while not stop.is_set():
        waiters = {asyncio.ensure_future(refresh.wait()), asyncio.ensure_future(stop.wait())}
        try:
            await asyncio.wait(waiters, timeout=delay, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for w in waiters:
                w.cancel()
        if stop.is_set():
            return
        refresh.clear()
        try:
            await pipeline.cycle()
        except Exception:  # one bad cycle must not end the service
            logger.exception("feed cycle failed")
        delay = settings.cycle_s


async def serve(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="sc-feed: private news + AI timeline")
    parser.add_argument("--log-level", default="info")
    parser.add_argument("--once", action="store_true", help="run one fetch cycle, print its stats and exit")
    args = parser.parse_args(argv)
    logging.basicConfig(level=getattr(logging, args.log_level.upper(), logging.INFO),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s", stream=sys.stdout)

    settings = load_feed_settings()
    tokens = load_tokens(settings.tokens_file)
    encoder = MiniLMEncoder(models_dir=str(settings.models_dir) if settings.models_dir else None)
    store = FeedStore(settings.db_path)
    core = CoreClient.from_file(settings.core_url, settings.core_token_file, timeout_s=settings.write_timeout_s) \
        if settings.write_with_llm else None
    fetcher = Fetcher(settings)
    pipeline = Pipeline(settings, store, encoder, fetcher, Writer(core, temperature=settings.post_temperature, skeptic=settings.write_skeptic),
                        Notifier(settings.ntfy_url))
    llm_enabled = core is not None and core.enabled
    try:
        if args.once:
            stats = await pipeline.cycle()
            print(stats)
            return 0 if stats.fetched_ok or stats.not_modified else 1

        refresh, stop = asyncio.Event(), asyncio.Event()
        app = create_app(settings, store, tokens, refresh=refresh, llm_enabled=llm_enabled)
        tls = {}
        if settings.tls_cert is not None:
            tls = {"ssl_certfile": str(settings.tls_cert), "ssl_keyfile": str(settings.tls_key)}
        server = uvicorn.Server(uvicorn.Config(app, host=settings.bind_host, port=settings.bind_port,
                                               log_level="warning", access_log=False, lifespan="off",
                                               timeout_graceful_shutdown=5, **tls))
        loop = asyncio.get_running_loop()

        def _stop() -> None:
            stop.set()
            server.should_exit = True

        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, _stop)
        logger.info("sc-feed on %s:%d — %d sources, %d accounts, model lane %s, store %s",
                    settings.bind_host, settings.bind_port, sum(s.enabled for s in settings.sources),
                    len(settings.accounts), "on" if llm_enabled else "OFF (headlines only)",
                    await asyncio.to_thread(store.stats))
        cycles = asyncio.create_task(cycle_loop(pipeline, settings, refresh, stop))
        try:
            await server.serve()
        finally:
            stop.set()
            cycles.cancel()
            try:
                await cycles
            except asyncio.CancelledError:
                pass
        return 0
    finally:
        await fetcher.close()
        if core is not None:
            await core.close()
        store.close()
        logger.info("sc-feed stopped")


def main(argv: list[str] | None = None) -> int:
    try:
        return asyncio.run(serve(argv))
    except (FileNotFoundError, PermissionError, ValueError) as exc:
        logging.getLogger("sc.feed").error("refusing to start: %s", exc)
        print(f"sc-feed: refusing to start: {exc}", file=sys.stderr)
        return 78


if __name__ == "__main__":
    raise SystemExit(main())
