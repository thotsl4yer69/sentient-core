"""sc-core entry point: ``python -m sc.core``.

Refuses to start (exit 78, EX_CONFIG) on a missing or world-readable token file,
a missing persona or MiniLM model, or an invalid setting.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import sys
import time

import uvicorn

from sc.api import create_app
from sc.auth import load_tokens
from sc.brain import Brain
from sc.bus import Bus
from sc.config import load_settings, sampling
from sc.embed import MiniLMEncoder
from sc.home import HomeControl
from sc.llm import LLMClient
from sc.memory import MemoryStore

logger = logging.getLogger("sc.core")


def _logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stdout,
    )


async def serve(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sentient Core brain (sc-core)")
    parser.add_argument("--log-level", default="info")
    parser.add_argument("--voice", action="store_true", help="tell Cortana she can listen and speak")
    args = parser.parse_args(argv)
    _logging(args.log_level)

    settings = load_settings()
    tokens = load_tokens(settings.tokens_file)
    encoder = MiniLMEncoder(models_dir=str(settings.models_dir) if settings.models_dir else None)
    store = MemoryStore(settings.db_path, encoder)
    llm = LLMClient(settings.llm_url, settings.llm_model, connect_timeout_s=settings.llm_connect_timeout_s,
                    thinking=settings.llm_thinking, sampling=sampling(settings))
    bus = home = senses = None
    if settings.home_control or settings.senses:
        bus = Bus(settings.mqtt_host, settings.mqtt_port, settings.mqtt_user, settings.mqtt_password)
        if settings.home_control:
            home = HomeControl(bus)
        if settings.senses:
            from sc.senses import Senses

            senses = Senses(bus)
        bus.start()
        if home is not None:
            asyncio.get_running_loop().run_in_executor(None, _refresh_when_connected, bus, home)
    media_tools = _media_tools(settings) if (settings.media_tools and home is not None) else None
    brain = Brain(settings, store, llm, voice_enabled=args.voice, home=home, senses=senses, media_tools=media_tools)
    if media_tools is None and settings.requests:
        # Downloads still want Jellyfin for the already-have check and ready verify,
        # even when the media playback tools are off.
        brain.requests.attach(jellyfin=_jellyfin(settings))
    start = os.environ.get("SC_TEST_CLOCK_START")
    if start:  # tests only: a real-model test's prompt carries the time, so pin where her clock starts
        t0 = time.time()
        brain.clock = lambda: float(start) + (time.time() - t0)
        logger.warning("test clock: starts at %s", start)
    brain.bus = bus
    mind_task = _start_mind(settings, store, brain, bus)
    harness_tasks = _start_harness(settings, store, brain, bus, home=home)
    app = create_app(settings, brain, tokens)

    tls = {}
    if settings.tls_cert is not None:
        tls = {"ssl_certfile": str(settings.tls_cert), "ssl_keyfile": str(settings.tls_key)}
    health = await brain.health()
    logger.info("sc-core starting on %s:%d — users=%s memories=%d llm=%s",
                settings.bind_host, settings.bind_port, sorted(tokens.users),
                health["memory"]["memories"], health["llm"]["status"])
    if settings.lan_exposed:
        logger.warning("listening beyond loopback on %s (%s); every request needs a bearer token",
                       settings.bind_host, "TLS" if tls else "PLAIN HTTP, allow_plain_lan")

    config = uvicorn.Config(app, host=settings.bind_host, port=settings.bind_port, log_level="warning",
                            access_log=False, lifespan="off", timeout_graceful_shutdown=5, **tls)
    server = uvicorn.Server(config)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, lambda: setattr(server, "should_exit", True))
    try:
        await server.serve()
    finally:
        if mind_task is not None:
            brain.mind_loop.stop()
            mind_task.cancel()
        for stopper, task in harness_tasks:
            stopper()
            task.cancel()
        if bus is not None:
            bus.stop()
        await brain.requests.close()
        await llm.close()
        store.close()
        logger.info("sc-core stopped")
    return 0


def _start_mind(settings, store, brain, bus):
    """Facts, core blocks, nightly reflection, decide and heartbeat (sc/mind.py, sc/agency.py).
    The loop runs as a task here because uvicorn runs with lifespan off."""
    if not (settings.mind or settings.decide or settings.heartbeat):
        return None
    from sc.agency import Agency
    from sc.facts import FactStore
    from sc.mind import Mind

    agency = None
    if settings.decide or settings.heartbeat:
        checklist = settings.heartbeat_path
        if not checklist.is_file():
            checklist = settings.persona_path.with_name("heartbeat.md")
        agency = Agency(settings, brain, bus=bus, checklist_path=checklist)
        brain.agency = agency
    facts = FactStore(store)
    learn = None
    if settings.mind and settings.learn:
        from sc.learn import LearnStore

        learn = LearnStore(store)
    mind = Mind(settings, facts, brain, agency=agency, learn=learn)
    if settings.mind:
        brain.mind = mind
    logging.getLogger("sc.core").info("mind on (facts=%s learn=%s decide=%s heartbeat=%s): %s %s", settings.mind,
                                      learn is not None, settings.decide, settings.heartbeat, facts.stats(),
                                      learn.stats() if learn else "")
    brain.mind_loop = mind
    return asyncio.get_running_loop().create_task(mind.run(), name="sc-mind")


def _start_harness(settings, store, brain, bus, home=None):
    """The agent loop's workspace, offline library, timers, idle-lane jobs and the
    download watcher (sc/harness.py, sc/jobs.py, sc/requests.py).
    Returns (stop, task) pairs. Any part that fails to start is left off; she still talks."""
    log = logging.getLogger("sc.core")
    tasks = []
    if not (settings.agent or settings.work or settings.model_swap):
        return tasks
    from sc.harness import Harness
    from sc.jobs import Clock, Jobs
    from sc.knowledge import Knowledge
    from sc.workspace import WorkStore

    work = knowledge = None
    try:
        work = WorkStore(store) if settings.work else None
    except Exception:
        log.exception("workspace off")
    try:
        knowledge = Knowledge.from_settings(settings)
    except Exception:
        log.exception("offline library off")
    harness = Harness(brain, work=work, knowledge=knowledge) if settings.agent else None
    brain.work, brain.knowledge, brain.harness = work, knowledge, harness
    loop = asyncio.get_running_loop()
    if work is not None:
        jobs = Jobs(settings, brain, work, harness, bus=bus, knowledge=knowledge)
        brain.jobs = jobs
        tasks.append((jobs.stop, loop.create_task(jobs.run(), name="sc-jobs")))
        clock = Clock(work, bus, tz=settings.timezone)
        tasks.append((clock.stop, loop.create_task(clock.run(), name="sc-clock")))
        if settings.requests:
            # Beside the timer Clock, not in the idle-lane jobs: a download watch must
            # keep polling (plain code, ~45 s) and announce exactly once, across restarts.
            from sc.requests import RequestWatcher

            brain.requests.attach(work=work, bus=bus, home=home)
            watcher = RequestWatcher(brain.requests)
            tasks.append((watcher.stop, loop.create_task(watcher.run(), name="sc-requests")))
    if getattr(brain, "swap", None) is not None and settings.model_swap:
        swap_task = loop.create_task(_swap_idle_loop(brain), name="sc-modelswap")
        tasks.append((swap_task.cancel, swap_task))
    log.info("harness %s: work=%s library=%s", "on" if harness else "off", work.stats() if work else None,
             knowledge.describe() if knowledge else None)
    return tasks


async def _swap_idle_loop(brain):
    """Phase 9: swap back to the resident chat model after the idle timeout.
    Plain code on a slow tick; a failed swap-back logs and retries next tick,
    chat is never blocked by it."""
    import asyncio as _asyncio
    import logging as _logging
    while True:
        await _asyncio.sleep(15)
        try:
            await brain.swap.tick()
        except Exception:
            _logging.getLogger("sc.core").exception("model swap-back failed; will retry")


def _jellyfin(settings):
    from pathlib import Path

    from sc.media import Jellyfin

    key_file = Path(settings.jellyfin_key_path)
    if not settings.jellyfin_url:
        return None
    try:
        return Jellyfin(settings.jellyfin_url, key_file.read_text(encoding="utf-8").strip())
    except OSError as exc:
        logging.getLogger("sc.core").warning("Jellyfin off: can't read %s (%s)", key_file, exc)
        return None


def _media_tools(settings):
    from sc.media import MediaTools

    return MediaTools(_jellyfin(settings), settings.dlna_renderer)


def _refresh_when_connected(bus: Bus, home: HomeControl) -> None:
    """Ask Home Assistant for a fresh catalog once MQTT is up (it is retained, but may be old)."""
    if bus.connected.wait(30):
        home.ask_refresh()


def main(argv: list[str] | None = None) -> int:
    try:
        return asyncio.run(serve(argv))
    except (FileNotFoundError, PermissionError, ValueError) as exc:
        logging.getLogger("sc.core").error("refusing to start: %s", exc)
        print(f"sc-core: refusing to start: {exc}", file=sys.stderr)
        return 78  # EX_CONFIG: systemd won't hammer-restart a config error


if __name__ == "__main__":
    raise SystemExit(main())
