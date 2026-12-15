# Sentient Core

Local-first AI assistant ("Cortana") for one NVIDIA Jetson Orin Nano 8 GB. Nothing runs in the cloud.

![Platform](https://img.shields.io/badge/platform-Jetson%20Orin%20Nano-orange)
![Python](https://img.shields.io/badge/python-3.10%2B-blue)
![License](https://img.shields.io/badge/license-MIT-green)

The runbook is **[deploy/v3/README.md](deploy/v3/README.md)**: install, upgrade, models, backup and
every service's settings.

## What runs

| unit | what |
|---|---|
| `sc-llm` | llama.cpp `llama-server` in NVIDIA's Jetson container, one model at a time. Default: **Qwen3 4B Instruct 2507 abliterated** (`huihui-qwen3-4b`). `sc-model` switches models and rolls back on failure. |
| `sc-core` | turns, persona, SQLite memory, facts, decide, heartbeat, house control through Home Assistant (KEEP) |
| `sc-agent` | Ollama-compatible API so Home Assistant's Assist pipeline talks to Cortana |
| `sc-stt` / `sc-wyoming` | whisper.cpp speech-to-text, and a Wyoming wrapper for Assist |
| `sc-voice` | local mic loop: wake word, VAD, Piper TTS, barge-in (needs a USB audio device) |
| `sc-avatar` | ATHENA screen: VRM avatar with lip sync, chat, model picker |
| `sc-oracle`, `sc-apps`, `sc-sdr`, `sc-net`, `sc-feed`, `sc-model-picker` | small extras that publish to MQTT for KEEP |

## Layout

- `sc/`: the Python package (all services above)
- `deploy/v3/`: installer, `cortana-upgrade.sh`, `athena-update.sh`, `sc-model`, backups, systemd units, examples
- `deploy/vision-nodes/`: pi1's camera detector, read by `sc/senses.py`
- `personality/`: Cortana's persona and heartbeat notes
- `tools/`: cutover, health check, backup and acceptance tools
- `tests/sc`, `tests/unit`, `tests/airi`: the test suites CI runs
- `campaign/`: the rebuild's target, register and log

## Develop

```sh
make install     # pip install -e ".[dev]"
make lint        # ruff
make test        # tests/sc and tests/unit
```

## History

The v2 stack (`sentient/`, `services/`, `interfaces/`, the `sentient-*` systemd units, the AIRI card and
their docs) was retired after the v3 cutover on 2026-12-12 and removed on 2026-12-15. It stays in git
history: `main` at commit `434afd7` is the last version with it.

See [SECURITY.md](SECURITY.md) for the credential policy.
