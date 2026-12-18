"""Settings for sc-core.

Read from a TOML file (``SC_CONFIG``, default ``/etc/sc/sc.toml``) and then
from ``SC_*`` environment variables, which win. Secrets never live here: bearer
tokens are read from ``tokens_file`` (root-owned, 0600 or 0640).
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - exercised on the Jetson's Python 3.10
    import tomli as tomllib

DEFAULT_CONFIG_PATH = Path("/etc/sc/sc.toml")
REPO_ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class Settings:
    # HTTP API (AIRI and sc-voice both use it). Loopback unless set otherwise.
    bind_host: str = "127.0.0.1"
    bind_port: int = 8770
    # Exact browser origins allowed to call the API (e.g. the AIRI page).
    cors_origins: tuple[str, ...] = ()
    # TLS for anything beyond loopback: bearer tokens must not cross Wi-Fi in
    # clear text. A LAN bind without a cert is refused unless allow_plain_lan.
    tls_cert: Path | None = None
    tls_key: Path | None = None
    allow_plain_lan: bool = False

    # llama.cpp llama-server
    llm_url: str = "http://127.0.0.1:18080"
    llm_model: str = "local"
    llm_connect_timeout_s: float = 3.0
    # Let reasoning models think before answering (slow; spends max_tokens on it).
    llm_thinking: bool = False
    # Sampling the model's makers recommend for Qwen3 Instruct (temperature is set per turn below).
    # top_k 0 or top_p 1.0 means "off"; min_p 0 is llama-server's off already.
    llm_top_p: float = 0.8
    llm_top_k: int = 20
    llm_min_p: float = 0.0

    # Turn deadlines
    voice_queue_s: float = 2.0
    chat_queue_s: float = 30.0
    voice_first_token_s: float = 8.0
    chat_first_token_s: float = 30.0
    voice_total_s: float = 25.0
    chat_total_s: float = 120.0
    voice_max_tokens: int = 160
    chat_max_tokens: int = 1024
    temperature: float = 0.7
    # Background work (sc-feed). Runs only while no person is waiting; any
    # voice or chat turn pre-empts it.
    background_queue_s: float = 900.0
    background_first_token_s: float = 90.0
    background_total_s: float = 150.0
    background_max_tokens: int = 320
    background_retries: int = 4

    # Storage and identity
    db_path: Path = Path("/var/lib/sc/sc.db")
    tokens_file: Path = Path("/etc/sc/tokens")
    persona_path: Path = REPO_ROOT / "personality" / "cortana.md"
    assistant_name: str = "Cortana"
    timezone: str = "Australia/Melbourne"

    # Conversation and memory
    session_idle_s: float = 1800.0
    history_turns: int = 8
    memory_top_k: int = 6
    memory_min_score: float = 0.35
    models_dir: Path | None = None
    # /v1/audio/speech (OpenAI shape) for clients that play speech themselves, e.g. AIRI's avatar,
    # whose lip sync follows the audio it plays. Off unless a Piper voice is set here.
    tts_voice: Path | None = None
    tts_max_chars: int = 2000

    # MQTT: the Orin's own mosquitto, bridged to Home Assistant's broker. The password comes from
    # the environment (SC_MQTT_PASSWORD, from /etc/sc/mqtt.env), never from this file.
    mqtt_host: str = "127.0.0.1"
    mqtt_port: int = 1883
    mqtt_user: str = ""
    mqtt_password: str = ""
    # Cortana controls KEEP's house through Home Assistant (sc/home.py). How long a turn waits
    # for Home Assistant to confirm a command before she answers anyway.
    home_control: bool = False
    home_wait_voice_s: float = 4.0
    home_wait_chat_s: float = 15.0
    # Camera detections and radio in her context (sc/senses.py).
    senses: bool = False
    # Media tools (sc/media.py): Spotify and TV apps through KEEP, Jellyfin search, DLNA push.
    media_tools: bool = False
    jellyfin_url: str = ""                       # e.g. http://192.168.1.168:8096 (as the TVs reach it)
    jellyfin_key_path: str = "/etc/sc/jellyfin.key"  # one line: a Jellyfin API key (not in sc.toml)
    dlna_renderer: str = "samsung"               # which DLNA TV "the Samsung" means (name or maker match)
    media_router: bool = True                    # let the model pick a media tool when the rules don't
    # Presence and occupancy (sc/home.py, runbook section 27). KEEP publishes
    # person.jack (+ household) and, only if sensors exist, room occupancy in
    # the house catalog; she reads them, never guesses them. A presence change
    # younger than presence_debounce_s is worded as just-arrived/just-left
    # (presence can flap; debounce the entity in HA too). A catalog older than
    # presence_stale_s makes presence last-known wording, and proactive speech
    # treats it as unknown (which allows, as before) rather than routing on
    # stale occupancy. Presence is household data: shown to the owner and
    # task_household members, not to guests. No switch: unpublished presence
    # is simply unknown, and she says so.
    presence_debounce_s: float = 120.0
    presence_stale_s: float = 300.0
    # Speak through any speaker (sc/speak.py, runbook section 23). Needs home_control and
    # script.keep_cortana_speak in Home Assistant; without the script in KEEP's catalog she
    # says it isn't set up and sends nothing, so this is safe to leave on. A dictated
    # message ("tell the lounge dinner's ready") speaks when asked; her own proactive
    # notices speak only inside speak_active_hours, at most speak_proactive_max_per_day
    # times a day, and not when presence says nobody is home (unknown presence allows;
    # known occupancy routes her own notices to an occupied room, section 27).
    # Timers and alerts (priority high) are exempt.
    speak: bool = True
    speak_default_room: str = "lounge"           # room when none is named (media_player.lounge_party_time)
    speak_active_hours: str = "08:00-22:00"      # proactive speech only; quiet hours are outside this
    speak_proactive_max_per_day: int = 4
    speak_max_chars: int = 240                   # longer messages are refused, never truncated
    speak_min_interval_s: float = 10.0           # per room, so a looping job can't chant
    speak_volume: float = 0.5                    # 0-1, before the cap
    speak_volume_cap: float = 0.7                # no room is spoken through louder than this
    # Per speaker: how she speaks there. alexa = Alexa announce (Echoes; Alexa's voice,
    # the only path an Echo accepts), tts = HA Piper via tts.speak, announce = Piper TTS
    # media source with announce:true (players that support arbitrary audio). Entries are
    # "room:via"; rooms not listed use alexa. Set a non-Echo player to tts/announce to
    # hear her Piper voice there.
    speak_via: tuple[str, ...] = ()
    speak_volume_caps: tuple[str, ...] = ()      # per-room caps, e.g. ["bedroom:0.4", "bathroom:0.5"]
    # Movie/TV requests (sc/requests.py, runbook section 24). "Download Dune Part Two" ->
    # already-have check in Jellyfin -> Radarr/Sonarr lookup ranked in code -> confirm echo
    # (pending action, 5 min) -> add -> watch polled ~45 s -> ready announcement through the
    # speak guardrails above, else a notice. Only the owner may request downloads, and every
    # download is confirmed first. Keys live in /etc/sc/*.key (0600), never in this file.
    # Quality profile id / root folder should be pinned here (discover once in the
    # Radarr/Sonarr UI); left at 0/"" the first profile/root folder reported is used and
    # logged loudly so it can be pinned. Series means the latest season, announced on the
    # first episode ready. requests_jellyfin_refresh isolates the unverified question of
    # whether Radarr's files are the files Jellyfin-on-ATHENA serves: on, ready also means
    # Jellyfin rescanned and can find the title; off, ready means downloaded only.
    requests: bool = True
    requests_owner: str = ""                     # who may download; "" means mind_owner
    radarr_url: str = "http://127.0.0.1:7878"
    sonarr_url: str = "http://127.0.0.1:8989"
    radarr_key_path: str = "/etc/sc/radarr.key"
    sonarr_key_path: str = "/etc/sc/sonarr.key"
    radarr_quality_profile_id: int = 0           # 0 = discover first profile and log it
    sonarr_quality_profile_id: int = 0
    radarr_root_folder: str = ""                 # "" = discover first root folder and log it
    sonarr_root_folder: str = ""
    requests_max_size_gb: float = 25.0           # hard cap per title; over it she refuses/reports
    requests_deadline_h: float = 24.0            # stop watching (and say so) after this
    requests_poll_s: float = 45.0                # watch poll interval, backing off per watch
    requests_confirm_expiry_s: float = 300.0     # a confirmation yes/no must arrive within this
    requests_stall_h: float = 6.0                # no progress this long = stalled notice
    requests_room: str = ""                      # ready-announcement room; "" = speak_default_room
    requests_jellyfin_refresh: bool = True       # rescan + verify in Jellyfin before "ready"
    # Generic task registry (sc/tasks.py, runbook section 25). Every task she can do is a
    # registry record (tier auto|confirm|never, who owner|household|anyone, executor);
    # these keys switch tasks off and say who is who. A disabled task is not offered to
    # the model, not claimed in her capabilities, and refused honestly when asked for.
    # Unknown task names are a startup error. Roles: the owner may ask for anything,
    # household members (listed here) may ask for household tasks, anyone else with a
    # token is "anyone" (guests). tasks_who tightens/loosens one task, e.g.
    # ["speak:household"]. The speak/requests flags above still gate those two tasks.
    task_owner: str = ""                         # "" means requests_owner, else mind_owner (jack)
    task_household: tuple[str, ...] = ()         # e.g. ["amy", "sam"]
    task_anyone: tuple[str, ...] = ()            # named guests (unlisted speakers are anyone too)
    tasks_disabled: tuple[str, ...] = ()         # e.g. ["tapline_routine"]
    tasks_enabled: tuple[str, ...] = ()          # allowlist when non-empty; disabled still wins
    tasks_who: tuple[str, ...] = ()              # e.g. ["speak:household"]
    tasks_confirm_expiry_s: float = 300.0        # generic confirm-tier pending action expiry
    # Multi-model swapping (sc/modelswap.py, runbook section 30). Chat is the resident
    # model; a task whose registry record declares model_role vision/decision borrows
    # the Orin by swapping through the model picker (sc-model test answer + rollback),
    # then swaps back after model_swap_idle_s with an empty queue. Never mid-turn.
    # model_roles maps role -> models.conf id; a role with no entry refuses honestly.
    # vision_cameras is the camera allowlist and ships EMPTY: Cortana can look at no
    # camera until Jack lists one ("front door:camera.front_door", optional extra
    # :trigger_entity fields for selective-inference gating, off unless listed).
    # decision_triage is off: rules stay the heartbeat triage until the benchmark
    # (tools/decision_bench.py) shows the small model beating them.
    model_swap: bool = True
    model_chat_id: str = "huihui-qwen3-4b"       # resident chat model (models.conf id)
    model_roles: tuple[str, ...] = ("vision:qwen3-vl-2b", "decision:qwen3-0.6b")
    model_picker_url: str = "http://127.0.0.1:8773"  # sc-model-picker loopback API
    model_swap_idle_s: float = 120.0             # swap back to chat after this idle
    vision_cameras: tuple[str, ...] = ()         # EMPTY = she may look at nothing
    vision_snapshot_dir: str = "/var/lib/sc/snapshots"  # HA writes snapshots here (verify live)
    decision_triage: bool = False                # experiment flag; rules remain default
    decision_threshold: float = 0.85             # score gate, enforced in code

    # Cortana's mind (sc/facts.py, sc/mind.py): consolidated facts with history, a per-person core block,
    # her own notes on working with the owner (revised nightly, every version kept), "forget that ...".
    # All of it runs on the background lane: only while nobody is talking, and any turn pre-empts it.
    mind: bool = True
    mind_owner: str = "jack"                    # whose one-on-one talks shape her own notes
    mind_interval_s: float = 120.0              # how often the background loop looks for work
    mind_consolidate_idle_s: float = 300.0      # a session must be this quiet before it's consolidated
    mind_core_facts: int = 12                   # facts in the person block (shown when they're alone)
    mind_facts_top_k: int = 4                   # extra facts recalled by relevance each turn
    mind_facts_min_score: float = 0.40          # how close a fact must be to the message to be brought up
    mind_reflect_hour: int = 3                  # local hour for the nightly reflection
    mind_self_max_chars: int = 700
    mind_self_max_changed: int = 3              # lines the reflection may change per night
    # Learning from use (sc/learn.py): lessons from the owner's corrections, one-line summaries of past
    # talks she can look back on, and a nightly tidy of lessons nobody uses. Needs mind = true.
    learn: bool = True
    learn_lessons_k: int = 3                    # relevant lessons per turn (pinned ones come on top)
    learn_episodes_k: int = 2                   # past-talk summaries when someone asks about the past
    learn_stale_days: float = 60.0              # a lesson unused this long is retired (restorable)
    learn_max_lessons: int = 40
    # Agency (sc/agency.py, runbook section 26). decide: indirect house asks ("it's too dark") ->
    # the model picks one KEEP action or nothing; KEEP stays the allowlist. heartbeat: a look at
    # the house every interval; she says something (MQTT sc/cortana/notice, spoken in a room only
    # when the speak guardrails allow) or runs one trusted action, at most heartbeat_max_per_day
    # times a day in all, with the cap and don't-repeat list persisted in SQLite so a restart
    # resets neither. Saying and acting have separate hours: heartbeat_say_hours "" means
    # speak_active_hours (08:00-22:00; outside it a heartbeat message is a notification, never
    # speech), heartbeat_act_hours "" means heartbeat_active_hours (the tick window; extend both
    # to 23:30 if a late-night pause is trusted, speech still stops at 22:00).
    # heartbeat_actions is TOOL ids, one exact action each ("pause:media_player.mami_minutes_tv",
    # "light_off:light.lounge_lamp") — never a bare entity id: trusting a TV must not also trust
    # turning it off. A bare entity id from an older config is ignored and logged, not widened.
    # Only quietening/stopping verbs can be trusted (pause, quieter, off, light_off, light_dim);
    # House Mode, scenes, heating and locks are never heartbeat actions, whatever is listed.
    # Empty by default on purpose: acting unprompted is opt-in, per action, after checking the
    # entity ids against the live catalog (runbook section 26 has the recommended list to paste).
    # Before acting she refuses a catalog older than heartbeat_catalog_max_age_s: acting on stale
    # state is how a pause lands on a TV someone just turned back on.
    decide: bool = True
    decide_timeout_s: float = 8.0
    heartbeat: bool = True
    heartbeat_interval_s: float = 1800.0
    heartbeat_active_hours: str = "08:00-22:00"
    heartbeat_say_hours: str = ""                # "" = speak_active_hours
    heartbeat_act_hours: str = ""                # "" = heartbeat_active_hours
    heartbeat_max_per_day: int = 4
    heartbeat_actions: tuple[str, ...] = ()      # tool ids only; empty = she notices, never acts
    heartbeat_catalog_max_age_s: float = 300.0   # refuse to act on a catalog older than this
    heartbeat_owner: str = ""                    # notice/action owner; "" = mind_owner
    heartbeat_room: str = ""                     # spoken-notice room; "" = speak_default_room
    heartbeat_path: Path = REPO_ROOT / "personality" / "heartbeat.md"
    # Harness (sc/harness.py, sc/tools.py): route, typed tools, check, answer. Ordinary chat skips it.
    agent: bool = True
    agent_voice_steps: int = 2          # model steps for a spoken ask (rules handle the common ones first)
    agent_chat_steps: int = 4
    agent_background_steps: int = 6     # a job started with "look into it"
    agent_voice_s: float = 10.0         # the whole loop's time budget per kind
    agent_chat_s: float = 45.0
    agent_background_s: float = 140.0
    agent_step_timeout_s: float = 20.0
    agent_step_tokens: int = 120
    agent_tool_timeout_s: float = 10.0
    # Self-model loop (sc/selfmodel.py, runbook section 28): every command, tool,
    # task, job, watcher and heartbeat outcome is written to the actions log, so
    # "what have you done today / why did you do that / what are you working on?"
    # answer from the record. The owner sees every action; anyone else only
    # actions that were for them. No switch: recording is part of acting.
    actions_retention_days: float = 90.0  # actions older than this are pruned on insert
    # Notes, timers, skills, background jobs and talk summaries (sc/workspace.py, sc/jobs.py)
    work: bool = True
    summaries: bool = True              # fold talk older than history_turns into a summary on the idle lane
    llm_ctx: int = 4096                 # the model's context size (models.conf), for the prompt budget
    # Offline knowledge (sc/knowledge.py); each is optional and nothing is downloaded
    knowledge_dirs: tuple[str, ...] = ()
    knowledge_db: Path | None = None    # default: knowledge.db beside db_path
    knowledge_zims: tuple[str, ...] = ()
    kiwix_url: str = ""

    @property
    def lan_exposed(self) -> bool:
        return self.bind_host not in {"127.0.0.1", "::1", "localhost"}


_ENV_PREFIX = "SC_"


def _coerce(name: str, value: Any, default: Any) -> Any:
    if isinstance(default, bool):
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in {"1", "true", "yes", "on"}
    if isinstance(default, int) and not isinstance(default, bool):
        return int(value)
    if isinstance(default, float):
        return float(value)
    if isinstance(default, tuple):
        if isinstance(value, (list, tuple)):
            return tuple(str(v) for v in value)
        return tuple(part.strip() for part in str(value).split(",") if part.strip())
    if isinstance(default, Path) or name in {"models_dir", "tls_cert", "tls_key", "tts_voice", "knowledge_db"}:
        return Path(str(value)).expanduser() if value not in (None, "") else None
    return str(value)


def load_settings(
    path: Path | None = None, env: Mapping[str, str] | None = None
) -> Settings:
    env = os.environ if env is None else env
    config_path = Path(env.get("SC_CONFIG", "")) if env.get("SC_CONFIG") else (path or DEFAULT_CONFIG_PATH)
    values: dict[str, Any] = {}
    if config_path.is_file():
        with config_path.open("rb") as handle:
            data = tomllib.load(handle)
        known = {f.name for f in fields(Settings)}
        unknown = set(data) - known
        if "mqtt_password" in data:
            raise ValueError(f"mqtt_password must not be in {config_path}: set SC_MQTT_PASSWORD (/etc/sc/mqtt.env)")
        if unknown:
            raise ValueError(f"unknown settings in {config_path}: {sorted(unknown)}")
        values.update(data)
    defaults = Settings()
    for f in fields(Settings):
        key = _ENV_PREFIX + f.name.upper()
        if key in env:
            values[f.name] = env[key]
    coerced = {
        name: _coerce(name, value, getattr(defaults, name)) for name, value in values.items()
    }
    settings = Settings(**coerced)
    _validate(settings)
    return settings


def _validate(s: Settings) -> None:
    if not 0 < s.bind_port < 65536:
        raise ValueError("bind_port must be 1-65535")
    if (s.tls_cert is None) != (s.tls_key is None):
        raise ValueError("set both tls_cert and tls_key, or neither")
    if s.lan_exposed and s.tls_cert is None and not s.allow_plain_lan:
        raise ValueError(
            f"bind_host {s.bind_host} is beyond loopback: set tls_cert/tls_key "
            "(deploy/v3/make-cert.sh), or allow_plain_lan = true to accept tokens in clear text"
        )
    for origin in s.cors_origins:
        if origin == "*" or not origin.startswith(("http://", "https://")):
            raise ValueError(f"cors_origins must be exact http(s) origins, got {origin!r}")
    for name in ("voice_queue_s", "chat_queue_s", "voice_first_token_s", "chat_first_token_s",
                 "voice_total_s", "chat_total_s", "session_idle_s", "background_queue_s",
                 "background_first_token_s", "background_total_s", "background_max_tokens"):
        if getattr(s, name) <= 0:
            raise ValueError(f"{name} must be positive")
    for name in ("mind_interval_s", "mind_consolidate_idle_s", "decide_timeout_s", "heartbeat_interval_s"):
        if getattr(s, name) <= 0:
            raise ValueError(f"{name} must be positive")
    for name in ("learn_lessons_k", "learn_episodes_k", "learn_stale_days", "learn_max_lessons"):
        if getattr(s, name) < 0:
            raise ValueError(f"{name} must be 0 or more")
    if not 0 <= s.mind_reflect_hour <= 23:
        raise ValueError("mind_reflect_hour must be 0-23")
    if not re.fullmatch(r"\d{1,2}:\d{2}-\d{1,2}:\d{2}", s.heartbeat_active_hours.replace(" ", "")):
        raise ValueError("heartbeat_active_hours must look like 08:00-22:00")
    for name in ("heartbeat_say_hours", "heartbeat_act_hours"):
        value = getattr(s, name)
        if value and not re.fullmatch(r"\d{1,2}:\d{2}-\d{1,2}:\d{2}", value.replace(" ", "")):
            raise ValueError(f"{name} must look like 08:00-22:00, or be empty")
    if s.heartbeat_max_per_day < 0 or s.heartbeat_catalog_max_age_s <= 0:
        raise ValueError("heartbeat_max_per_day must be 0 or more and "
                         "heartbeat_catalog_max_age_s must be positive")
    if not re.fullmatch(r"\d{1,2}:\d{2}-\d{1,2}:\d{2}", s.speak_active_hours.replace(" ", "")):
        raise ValueError("speak_active_hours must look like 08:00-22:00")
    if s.speak_proactive_max_per_day < 0 or s.speak_max_chars < 1 or s.speak_min_interval_s < 0:
        raise ValueError("speak_proactive_max_per_day and speak_min_interval_s must be 0 or more, "
                         "speak_max_chars 1 or more")
    if not 0.0 <= s.speak_volume <= 1.0 or not 0.0 < s.speak_volume_cap <= 1.0:
        raise ValueError("speak_volume must be 0-1 and speak_volume_cap above 0 and at most 1")
    if s.actions_retention_days < 1:
        raise ValueError("actions_retention_days must be 1 or more")
    if s.tasks_confirm_expiry_s <= 0:
        raise ValueError("tasks_confirm_expiry_s must be positive")
    if s.model_swap_idle_s < 0:
        raise ValueError("model_swap_idle_s must be 0 or more")
    if not 0.0 <= s.decision_threshold <= 1.0:
        raise ValueError("decision_threshold must be 0-1")
    # Role/camera entry shapes are validated by their parsers at startup too;
    # check here so a bad sc.toml fails with the config, not mid-turn.
    from sc.modelswap import parse_cameras, parse_role_models
    parse_role_models(s.model_roles)
    parse_cameras(s.vision_cameras)
    if s.presence_debounce_s < 0 or s.presence_stale_s <= 0:
        raise ValueError("presence_debounce_s must be 0 or more and presence_stale_s positive")
    for name in ("requests_max_size_gb", "requests_deadline_h", "requests_poll_s",
                 "requests_confirm_expiry_s", "requests_stall_h"):
        if getattr(s, name) <= 0:
            raise ValueError(f"{name} must be positive")
    if s.radarr_quality_profile_id < 0 or s.sonarr_quality_profile_id < 0:
        raise ValueError("radarr/sonarr quality profile ids must be 0 (discover) or a profile id")
    for name in ("radarr_url", "sonarr_url"):
        if getattr(s, name) and not getattr(s, name).startswith(("http://", "https://")):
            raise ValueError(f"{name} must be an http(s) URL")
    if not 0.0 <= s.temperature <= 2.0:
        raise ValueError("temperature must be 0-2")
    if not 0.0 < s.llm_top_p <= 1.0 or s.llm_top_k < 0 or not 0.0 <= s.llm_min_p < 1.0:
        raise ValueError("llm_top_p must be 0-1, llm_top_k 0 or more, llm_min_p 0-1")
    if s.background_retries < 0:
        raise ValueError("background_retries must be 0 or more")
    for name in ("agent_voice_steps", "agent_chat_steps", "agent_background_steps", "agent_step_tokens"):
        if getattr(s, name) < 1:
            raise ValueError(f"{name} must be 1 or more")
    for name in ("agent_voice_s", "agent_chat_s", "agent_background_s", "agent_step_timeout_s",
                 "agent_tool_timeout_s"):
        if getattr(s, name) <= 0:
            raise ValueError(f"{name} must be positive")
    if s.llm_ctx < 1024:
        raise ValueError("llm_ctx must be 1024 or more")
    if s.kiwix_url and not s.kiwix_url.startswith(("http://", "https://")):
        raise ValueError("kiwix_url must be an http(s) URL")


def sampling(s: Settings) -> dict[str, float]:
    """The sampling fields sent with every model request (temperature is chosen per turn)."""
    return {"top_p": s.llm_top_p, "top_k": s.llm_top_k, "min_p": s.llm_min_p}
