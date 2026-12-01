"""sc-feed settings: ``/etc/sc/feed.toml`` (``SCF_CONFIG``), then ``SCF_*`` env.

Scalars can be overridden by environment (``SCF_CYCLE_S=600``); sources and
accounts come from the file only.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

from sc.feed.text import slug

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - Python 3.10 on the Jetson
    import tomli as tomllib

DEFAULT_PATH = Path("/etc/sc/feed.toml")
KINDS = ("rss", "hn", "hf_papers", "bsky")
DEFAULT_URLS = {
    "hn": "https://hn.algolia.com/api/v1/search?tags=front_page&hitsPerPage=50",
    "hf_papers": "https://huggingface.co/api/daily_papers?limit=50",
    "bsky": "https://public.api.bsky.app",          # AppView base; no account needed
}


@dataclass(frozen=True)
class Source:
    name: str
    kind: str
    account: str
    url: str = ""
    handle: str = ""          # bsky actor (handle or DID)
    weight: float = 1.0       # ranking multiplier
    enabled: bool = True
    max_items: int = 40


@dataclass(frozen=True)
class Account:
    handle: str
    name: str
    voice: str = "plain, factual, wire-service tone"


@dataclass(frozen=True)
class FeedSettings:
    # HTTP (PWA + JSON API). Loopback unless set; LAN needs TLS like sc-core.
    bind_host: str = "127.0.0.1"
    bind_port: int = 8771
    tls_cert: Path | None = None
    tls_key: Path | None = None
    allow_plain_lan: bool = False

    db_path: Path = Path("/var/lib/sc/feed.db")
    tokens_file: Path = Path("/etc/sc/tokens")       # who may read the feed (chat-scoped people)
    core_url: str = "http://127.0.0.1:8770"          # sc-core, for the background model lane
    core_token_file: Path = Path("/etc/sc/feed.token")
    models_dir: Path | None = None
    timezone: str = "Australia/Melbourne"
    title: str = "1312 WIRE"

    # Ingest
    cycle_s: float = 900.0
    fetch_timeout_s: float = 20.0
    fetch_concurrency: int = 6
    max_body_bytes: int = 4_000_000
    item_max_age_h: float = 72.0
    user_agent: str = "sc-feed/1 (personal offline-first reader)"
    failure_backoff_max_s: float = 6 * 3600.0

    # Stories
    cluster_threshold: float = 0.60
    cluster_token_weight: float = 0.20
    story_window_h: float = 48.0
    update_new_sources: int = 2
    breaking_sources: int = 4
    breaking_window_h: float = 3.0

    # Writing
    write_with_llm: bool = True
    write_skeptic: bool = True        # the "skeptic" reply; turn off if your model's are poor
    max_posts_per_cycle: int = 12
    write_budget_s: float = 600.0
    write_timeout_s: float = 1200.0
    title_backlog_after_h: float = 3.0
    post_temperature: float = 0.3

    # Ranking
    half_life_h: float = 8.0

    # Push for breaking stories (self-hosted ntfy topic URL, e.g. http://127.0.0.1:8082/feed)
    ntfy_url: str = ""
    retention_days: int = 30

    sources: tuple[Source, ...] = field(default_factory=tuple)
    accounts: tuple[Account, ...] = field(default_factory=tuple)

    @property
    def lan_exposed(self) -> bool:
        return self.bind_host not in {"127.0.0.1", "::1", "localhost"}

    def account(self, handle: str) -> Account:
        for a in self.accounts:
            if a.handle == handle:
                return a
        return Account(handle=handle, name=handle)


_SCALARS = {f.name: f for f in fields(FeedSettings) if f.name not in {"sources", "accounts"}}
_PATHS = {"db_path", "tokens_file", "core_token_file", "models_dir", "tls_cert", "tls_key"}


def _coerce(name: str, value: Any, default: Any) -> Any:
    if name in _PATHS:
        return Path(str(value)).expanduser() if value not in (None, "") else None
    if isinstance(default, bool):
        return value if isinstance(value, bool) else str(value).strip().lower() in {"1", "true", "yes", "on"}
    if isinstance(default, int):
        return int(value)
    if isinstance(default, float):
        return float(value)
    return str(value)


def _sources(raw: list[dict[str, Any]]) -> tuple[Source, ...]:
    out: list[Source] = []
    names: set[str] = set()
    allowed = {f.name for f in fields(Source)}
    for i, entry in enumerate(raw, 1):
        if not isinstance(entry, dict):
            raise TypeError(f"sources[{i}] must be a table")
        unknown = set(entry) - allowed
        if unknown:
            raise ValueError(f"sources[{i}]: unknown keys {sorted(unknown)}")
        kind = str(entry.get("kind", "rss"))
        if kind not in KINDS:
            raise ValueError(f"sources[{i}]: kind must be one of {KINDS}")
        name = str(entry.get("name") or "").strip()
        if not name:
            raise ValueError(f"sources[{i}]: name is required")
        if name in names:
            raise ValueError(f"sources: duplicate name {name!r}")
        names.add(name)
        url = str(entry.get("url") or DEFAULT_URLS.get(kind, "")).strip()
        handle = str(entry.get("handle") or "").strip().lstrip("@")
        if kind == "bsky" and not handle:
            raise ValueError(f"source {name!r}: bsky needs handle")
        if not url.startswith(("http://", "https://")):
            raise ValueError(f"source {name!r}: url must be http(s)")
        weight = float(entry.get("weight", 1.0))
        if not 0.0 < weight <= 5.0:
            raise ValueError(f"source {name!r}: weight must be in (0, 5]")
        max_items = int(entry.get("max_items", 40))
        if not 1 <= max_items <= 200:
            raise ValueError(f"source {name!r}: max_items must be 1-200")
        out.append(Source(name=name, kind=kind, url=url, handle=handle,
                          account=slug(str(entry.get("account") or name)), weight=weight,
                          enabled=bool(entry.get("enabled", True)), max_items=max_items))
    return tuple(out)


def _accounts(raw: Any, sources: tuple[Source, ...]) -> tuple[Account, ...]:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise TypeError("accounts must be a table of tables: [accounts.<handle>]")
    out: dict[str, Account] = {}
    for handle, spec in raw.items():
        if not isinstance(spec, dict) or set(spec) - {"name", "voice"}:
            raise ValueError(f"accounts.{handle}: only name and voice are allowed")
        h = slug(handle)
        out[h] = Account(handle=h, name=str(spec.get("name") or h),
                         voice=str(spec.get("voice") or Account.voice))
    for s in sources:
        out.setdefault(s.account, Account(handle=s.account, name=s.account))
    return tuple(out.values())


def load_feed_settings(path: Path | None = None, env: Mapping[str, str] | None = None) -> FeedSettings:
    env = os.environ if env is None else env
    cfg = Path(env["SCF_CONFIG"]) if env.get("SCF_CONFIG") else (path or DEFAULT_PATH)
    data: dict[str, Any] = {}
    if cfg.is_file():
        with cfg.open("rb") as handle:
            data = tomllib.load(handle)
    unknown = set(data) - set(_SCALARS) - {"sources", "accounts"}
    if unknown:
        raise ValueError(f"unknown settings in {cfg}: {sorted(unknown)}")
    defaults = FeedSettings()
    values: dict[str, Any] = {k: v for k, v in data.items() if k in _SCALARS}
    for name in _SCALARS:
        key = "SCF_" + name.upper()
        if key in env:
            values[name] = env[key]
    coerced = {k: _coerce(k, v, getattr(defaults, k)) for k, v in values.items()}
    sources = _sources(data.get("sources") or [])
    settings = FeedSettings(**coerced, sources=sources, accounts=_accounts(data.get("accounts"), sources))
    _validate(settings, cfg)
    return settings


def _validate(s: FeedSettings, cfg: Path) -> None:
    if not s.sources:
        raise ValueError(f"no [[sources]] configured in {cfg}")
    if not any(src.enabled for src in s.sources):
        raise ValueError("every source is disabled")
    if not 0 < s.bind_port < 65536:
        raise ValueError("bind_port must be 1-65535")
    if (s.tls_cert is None) != (s.tls_key is None):
        raise ValueError("set both tls_cert and tls_key, or neither")
    if s.lan_exposed and s.tls_cert is None and not s.allow_plain_lan:
        raise ValueError(f"bind_host {s.bind_host} is beyond loopback: set tls_cert/tls_key "
                         "(deploy/v3/make-cert.sh) or allow_plain_lan = true")
    if s.cycle_s < 60:
        raise ValueError("cycle_s must be at least 60 (be polite to the sources)")
    for name in ("fetch_timeout_s", "item_max_age_h", "story_window_h", "breaking_window_h", "half_life_h",
                 "write_budget_s", "write_timeout_s", "title_backlog_after_h"):
        if getattr(s, name) <= 0:
            raise ValueError(f"{name} must be positive")
    if not 0.0 < s.cluster_threshold < 1.5:
        raise ValueError("cluster_threshold must be in (0, 1.5)")
    if not 1 <= s.fetch_concurrency <= 32:
        raise ValueError("fetch_concurrency must be 1-32")
    if s.max_posts_per_cycle < 0 or s.update_new_sources < 1 or s.breaking_sources < 2:
        raise ValueError("max_posts_per_cycle >= 0, update_new_sources >= 1, breaking_sources >= 2")
    if s.retention_days < 1:
        raise ValueError("retention_days must be at least 1")
    if s.ntfy_url and not s.ntfy_url.startswith(("http://", "https://")):
        raise ValueError("ntfy_url must be an http(s) URL")
    if not 0.0 <= s.post_temperature <= 2.0:
        raise ValueError("post_temperature must be 0-2")
