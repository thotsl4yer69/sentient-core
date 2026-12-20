# Sentient Core v3 on nanob — runbook

Four services on the one Jetson Orin Nano 8 GB, nothing in the cloud:

| unit | what | listens |
|---|---|---|
| `sc-llm` | llama.cpp `llama-server`, one model at a time; default **Qwen3 4B Instruct 2507 abliterated** (`huihui-qwen3-4b`, Q4_K_M), CUDA (pinned Jetson container, local model file) | 127.0.0.1:18080 |
| `sc-core` | turns, persona, memory (SQLite), OpenAI-compatible API for AIRI and sc-voice | 127.0.0.1:8770 (LAN only with TLS) |
| `sc-stt` | whisper.cpp `whisper-server`, base.en, CUDA | 127.0.0.1:18081 |
| `sc-voice` | USB mic/speaker, wake word, VAD, Piper TTS, barge-in | — |
| `sc-feed` (optional, `--feed`) | news + AI timeline PWA; posts written in sc-core's background lane | 127.0.0.1:8771 |

**Default model: Qwen3 4B Instruct 2507 abliterated (`huihui-qwen3-4b`)**, set by
`deploy/v3/cortana-upgrade.sh` since 2026-12-15. A fresh `install.sh` still downloads Gemma 4 E2B
as its first model (small and quick to fetch); run `cortana-upgrade.sh` or `sc-model use huihui-qwen3-4b`
after it to get the default. Qwen3 8B does not fit (section 11).

## Status on nano-desktop (192.168.1.160), 2026-12-13

- **Cutover done 2026-12-12** with `tools/nanob_cutover.sh go`: install, text test, enable at
  boot, then `verify` PASS after a cold reboot.
- **ATHENA and ORACLE are deleted** (code, units, venvs, Ollama and its models, `_retired/`),
  2026-12-12 and 2026-12-13. **Rollback is not possible**: `nanob_cutover.sh rollback` has nothing
  to put back. Recovery is from backups only: the 2026-12-09 full backup
  (`/mnt/orin-ai/backups/orin-backup-20261209T225724243235Z.tar.age`, also copied off the Orin and
  sha256-checked) and the nightly v3 backup (section 10).
- ATHENA's memories were in SQLite, not Redis (Redis was empty); the facts worth keeping were
  imported with `sc.migrate --athena-*` (section 5).
- Kept on the Orin: Gods Eye, T3MP3ST, IPTV playlist, media containers, mosquitto, redis.
  KEEP in Home Assistant is the one dashboard, so `sc-feed` is off.
- Rebuilt from the previous build, 2026-12-13: the AIRI 3D avatar with lip sync on any browser at
  home, `http://192.168.1.160:8780/` (section 13); the previous build's models, one at a time
  (section 11); a model picker in KEEP (section 14).
- **2026-12-15: ATHENA is back as the Orin's one screen**, `http://192.168.1.160:8780/` (section 13):
  the old ATHENA layout and avatar, improved, with lip sync from sc-core's voice, the chat, the model
  picker and the Orin's apps. It replaced the AIRI page (deleted). Qwen3 4B Instruct 2507 abliterated
  (`huihui-qwen3-4b`) is the default model; Qwen3 8B did not fit (section 11).
- **2026-12-15: repo cleanup.** The retired v2 stack (`sentient/`, `services/`, `interfaces/`, the old
  `systemd/` units and their tools, tests and docs) is no longer in this branch. It stays in git
  history: `main` at commit `434afd7` is the last version with it, if anything needs to be looked up.
- `sudo bash tools/nanob_cutover.sh verify` is the health check: it must end `Result: PASS`.

Sections 0-9 below are the runbook as it was followed. Where they talk about keeping the old
stack, stopping it reversibly or rolling back, that no longer applies on nano-desktop.

The old `sentient-*` units, Redis, mosquitto and Ollama are **not touched** by the
installer itself; on a fresh device they are stopped for the trial and retired
only after v3 passes acceptance.

Run every step on nanob from a checkout of this branch. Each step's check must
pass before the next.

## 0. Identity (A1)

```sh
python3 tools/sc_acceptance.py identity
```
Record the SSH host-key fingerprints in `campaign/LOG.md`. Every later session
must show the same fingerprints (192.168.1.168 has also been the Windows ATHENA box).

## 1. Backup first (A2)

Make the age key on another machine (`age-keygen -o nanob-backup-identity.txt`)
and keep that file off nanob except while verifying; only the `age1...` public
key goes on the command line.

```sh
command -v age >/dev/null || sudo apt-get install -y age     # Ubuntu universe; no upgrade
sudo python3 tools/orin_backup.py backup --dest /mnt/orin-ai/backups --profile nanob \
  --age-recipient age1... --dry-run          # then without --dry-run
sudo python3 tools/orin_backup.py verify --archive /mnt/orin-ai/backups/orin-backup-*.tar.age \
  --scratch /mnt/orin-ai/backups/restore-test-$(date +%s) --identity /offline/nanob-backup-identity.txt
```
See `docs/BACKUP.md`. Don't continue unless `verify` passes.

The nanob profile names every unit, `/etc` file and checkout the old stack was
known to use, and refuses to run if any is missing, listing them all. nanob
hasn't been seen since early November, so expect some. For each one, check
it is really gone (`systemctl cat <unit>`, `ls -l <path>`), not renamed. Then
rerun with the list you found. `--unit` and `--etc` replace the profile's
lists rather than adding to them, so name everything you want kept, e.g.
`--unit airi.service --unit mosquitto.service --unit redis-server.service ...`.
The old memories may be in Redis; the backup takes a live snapshot with
`redis-cli --rdb`, and `sc.migrate` (step 5) imports them read-only. Stop Redis only after that import, never before.
(On nano-desktop Redis was empty and ATHENA's memories were in SQLite; step 5 covers both.)

## 2. Free the GPU, the port and the microphone (reversible)

```sh
systemctl list-units 'sentient-*' 'orin-*' 'cortana-*' --no-pager    # note what's running
ollama ps                                                            # loaded models hold shared RAM
sudo docker rm -f sentient-jetson-llm 2>/dev/null || true           # old container on :18080 (if any)
sudo systemctl stop sentient-core.target orin-voice.service 2>/dev/null || true
```
`stop` only, so a reboot brings the old stack back until step 8. The old voice
services hold the USB microphone; sc-voice can't open it while they run.

## 3. Install

```sh
sudo apt install -y alsa-utils git cmake build-essential iproute2
export HF_TOKEN=...          # only if the Gemma repo asks for it (gated)
sudo deploy/v3/install.sh --users jack,partner --voice --dry-run
sudo deploy/v3/install.sh --users jack,partner --voice
```
Tokens: `/root/sc-tokens.txt` (root only). Give each person only their own line.
Re-running the installer is safe; it keeps `/etc/sc/*` and the memory database.

## 4. Start and check

```sh
sudo systemctl start sc-llm sc-core            # trial run, not enabled at boot yet
curl -s http://127.0.0.1:8770/healthz          # "status":"ok" once the model has loaded
sudo -u sc /opt/sc/venv/bin/python -m sc.voice --list-devices
sudo systemctl start sc-stt sc-voice
journalctl -fu sc-voice                         # "sc-voice ready", then "capture on plughw:CARD=..."
```

## 5. Bring the old memories across

```sh
systemctl is-active --quiet redis-server || sudo systemctl start redis-server   # step 2 may have stopped it with the old target
sudo -u sc env SC_CONFIG=/etc/sc/sc.toml /opt/sc/venv/bin/python -m sc.migrate --owner jack --dry-run
sudo -u sc env SC_CONFIG=/etc/sc/sc.toml /opt/sc/venv/bin/python -m sc.migrate --owner jack
```
Read-only on Redis. Old memories become Jack's private memories.

ATHENA kept its memory in SQLite, not Redis (on nano-desktop Redis was empty). Import it
the same way, read-only. The sc user needs read access, so give it copies:
```sh
sudo install -d -m 750 -o root -g sc /var/tmp/athena
sudo install -m 440 -o root -g sc /mnt/orin-ai/data/memory.db /mnt/orin-ai/data/explicit-memory-v1.sqlite3 /var/tmp/athena/
sudo -u sc env SC_CONFIG=/etc/sc/sc.toml /opt/sc/venv/bin/python -m sc.migrate --owner jack \
  --athena-memory /var/tmp/athena/memory.db --athena-explicit /var/tmp/athena/explicit-memory-v1.sqlite3 --dry-run
# same without --dry-run, then: sudo systemctl restart sc-core && sudo rm -rf /var/tmp/athena
```
Imported: explicit and observed facts, active explicit records. Not imported: facts the old
model inferred, its summaries, forgotten/superseded records, and (unless
`--athena-conversations`) the conversation log, which on nano-desktop was commands, test
prompts and speech-to-text of the TV. Done on nano-desktop 2026-12-13: 4 of 6 facts,
store 31 -> 35, recall checked through sc-core.

## 6. Acceptance (campaign/TARGET.md)

```sh
# The talking checks (text, memory, resources) store everything they say as the speaker's real
# memory, so they refuse to run as Jack: give a test person a token and use --user tester.
python3 tools/sc_acceptance.py --user tester text         # B1: 10 turns, context, latency
python3 tools/sc_acceptance.py --user tester memory --seed     # D1/D2 part 1
sudo reboot
python3 tools/sc_acceptance.py --user tester memory --verify   # D1 ≥18/20 after reboot, D2 0/5 leaks
# C1: say "Hey Jarvis" + a question, 10 times, waiting for each reply. Then:
python3 tools/sc_acceptance.py voice --since "15 min ago"
python3 tools/sc_acceptance.py exposure --allow 22        # G1 (add 8770 if LAN+TLS)
python3 tools/sc_acceptance.py --user tester resources --minutes 60   # F1
SC_TEST_LLM_URL=http://127.0.0.1:18080 SC_TEST_STRICT=1 \
  /opt/sc/venv/bin/python -m pytest tests/sc/test_real_model.py -s   # B1 strict, from the checkout
```
E1: `sudo systemctl kill sc-core` (then sc-llm, sc-stt, sc-voice), three times
each; `text` must pass again within 15 s. E2: unplug and replug the USB audio
three times; a spoken turn must work within 10 s of each replug
(`journalctl -u sc-voice` shows "capture ... ended" then "capture on ..."). E3: ten
power-cycles, `text` passing within 120 s each time (enable at boot first:
`sudo systemctl enable sc.target sc-llm sc-core sc-stt sc-voice`).
Every result is appended to `sc-acceptance.jsonl`; paste it into `campaign/LOG.md`.

## 7. AIRI (elsewhere)

On nano-desktop the screen is ATHENA (section 13); AIRI is no longer installed there.
The steps below are for an AIRI running on another machine that talks to sc-core directly.

AIRI → Settings → Providers → Chat → **OpenAI Compatible**:

* Base URL: `http://127.0.0.1:8770/v1` only when the browser or AIRI app runs on
  nanob itself (127.0.0.1 is always the device the browser is on). From a phone
  or PC, use `https://<nanob-ip>:8770/v1` after enabling TLS:
  ```sh
  sudo deploy/v3/make-cert.sh <nanob-ip> nanob
  # /etc/sc/sc.toml: bind_host = "0.0.0.0", tls_cert/tls_key = /etc/sc/tls/server.{crt,key}
  sudo systemctl restart sc-core
  ```
  and install `/etc/sc/tls/ca.crt` as trusted on the AIRI device.
* API key: that person's token from `/root/sc-tokens.txt`.
* Model: `cortana`. Then Settings → Modules → Consciousness → select it.

* Browser only: allow the AIRI page's origin. It's the scheme, host and port
  in the address bar where AIRI is open, e.g. `http://192.168.1.159:5173`. The
  old AIRI's port was never confirmed, so read it from the address bar. Put it in
  `/etc/sc/sc.toml` as `cors_origins = ["http://192.168.1.159:5173"]`, then
  `sudo systemctl restart sc-core`. Without it the browser blocks every reply,
  and AIRI shows a network error while sc-core logs nothing. Each origin must
  match exactly: `localhost` and `127.0.0.1` count as different origins.

The AIRI web page served over https can only call an https endpoint; the AIRI
desktop app can use either. Leave AIRI's own speech modules off: speech runs
on nanob's speakerphone.

## 8. Make it permanent / roll back

Permanent, after acceptance passes:
```sh
sudo systemctl enable sc.target sc-llm sc-core sc-stt sc-voice
# then retire the old sentient-* units (done on nano-desktop; the old tool for this,
# tools/orin_reconcile.py, is kept in git history at main commit 434afd7)
```
Rolling back (only while the old stack still exists on the device):
```sh
sudo systemctl disable --now sc-voice sc-stt sc-core sc-llm sc.target
sudo systemctl start sentient-core.target orin-voice.service
```
`/var/lib/sc` (memory), `/etc/sc` (config, tokens) and `/opt/sc` stay in place.
On nano-desktop there is nothing to roll back to: the old stack was deleted on 2026-12-12/13.

## 9. Feed: private news + AI timeline (optional)

sc-feed fetches the sources in `/etc/sc/feed.toml` every 15 minutes, clusters
them into stories with the same MiniLM sc-core uses (CPU), and posts each story
from a synthetic account. The text is written by Gemma through sc-core's
**background lane**: the lowest priority, pre-empted at once by any voice or
chat turn and retried later. Each post is checked against its sources: any
number or name that isn't in them throws the post away, and the source
headline is used instead. With the model busy or down, you still get headlines.

```sh
sudo deploy/v3/install.sh --feed --dry-run
sudo deploy/v3/install.sh --feed          # adds a 'feed background' token, restarts sc-core if running
sudo systemctl enable --now sc-feed
sudo -u sc env SCF_CONFIG=/etc/sc/feed.toml /opt/sc/venv/bin/python -m sc.feed --once   # one cycle, prints stats
journalctl -fu sc-feed                    # "cycle: N due, N ok, ... llm posts, ... title posts"
curl -s http://127.0.0.1:8771/healthz     # "ok" once a cycle has run
```

Open it from your phone over an SSH tunnel (`ssh -L 8771:127.0.0.1:8771 nanob`,
then http://127.0.0.1:8771) or Tailscale, or put it on the LAN with sc-core's
certificate (`bind_host = "0.0.0.0"` plus `tls_cert`/`tls_key` in
`/etc/sc/feed.toml`, then `python3 tools/sc_acceptance.py exposure --allow 22
--allow 8771`). Sign in with your own line's token from `/root/sc-tokens.txt`.
Service tokens (`voice`, `feed`) are refused. "Add to Home Screen" installs it as
an app; the shell and the last timeline work offline.

Breaking push: set `ntfy_url` to a self-hosted ntfy topic. Rollback:
`sudo systemctl disable --now sc-feed` (sc-core keeps working; the feed token
just goes unused). The feed database is `/var/lib/sc/feed.db`, separate from
memory.


On nano-desktop the feed is **off** (2026-12-13): KEEP in Home Assistant is the
one dashboard there, and `tools/nanob_cutover.sh verify` fails if sc-feed is
switched back on.

## 10. Nightly backup of v3's own state

`/var/lib/sc` (memory, feed) and `/etc/sc` (config, tokens) are not covered by
`tools/orin_backup.py`. `sc-backup.timer` makes an age-encrypted copy every
night at 03:40: SQLite online backups (integrity-checked, taken as the `sc`
user so the live databases are never touched by root), `/etc/sc` and the sc
unit files, with a SHA256SUMS manifest inside. The newest 14 are kept.

```sh
sudo install -m 755 deploy/v3/sc-backup.sh /usr/local/sbin/sc-backup
sudo install -m 644 deploy/v3/units/sc-backup.service deploy/v3/units/sc-backup.timer /etc/systemd/system/
age-keygen -y identity.txt | sudo tee /etc/sc/backup.recipients     # public key only; keep identity.txt off the Orin
printf 'SC_BACKUP_DIR=/mnt/orin-ai/backups/sc-v3\nSC_BACKUP_REQUIRE_MOUNT=/mnt/orin-ai\n' | sudo tee /etc/sc/backup.env
sudo systemctl daemon-reload && sudo systemctl enable --now sc-backup.timer
sudo systemctl start sc-backup && journalctl -u sc-backup -n 3
```

Restore (on a machine holding the identity):
```sh
age -d -i identity.txt sc-<stamp>.tar.age | tar -x && (cd sc && sha256sum -c SHA256SUMS)
sudo systemctl stop sc.target
sudo cp -a sc/etc-sc/. /etc/sc/ && sudo install -o sc -g sc -m 600 sc/var-lib-sc/*.db /var/lib/sc/
sudo rm -f /var/lib/sc/*.db-wal /var/lib/sc/*.db-shm && sudo systemctl start sc.target
```

## 11. Models: one loaded at a time (`sc-model`)

The Orin has 8 GB shared by CPU and GPU, so sc-llm serves one model; `sc-model` swaps it,
as the previous build's switcher did. Models are listed in `/etc/sc/models.conf`
(`deploy/v3/models.conf.example`); the files live in `/opt/sc/models` (a hardlink from
`/mnt/orin-ai/models/gguf` costs no space, both are on the NVMe).
```sh
sudo install -m 755 deploy/v3/sc-model.sh /usr/local/sbin/sc-model
sudo install -m 640 -o root -g sc deploy/v3/models.conf.example /etc/sc/models.conf
sudo sc-model                     # list, * = loaded
sudo sc-model use huihui-qwen3-4b # restart sc-llm on it, require an answer, else put the old one back
```
nano-desktop: `huihui-qwen3-4b` (Qwen3 4B Instruct 2507 abliterated, **the default** since 2026-12-15,
when Qwen3 8B did not fit), `gemma4-e2b` (Gemma 4 E2B QAT q4_0, the installer's first model) and
the previous build's 3B models: Qwen2.5 3B, Qwen2.5 Coder 3B, Llama 3.2 3B, Granite 4.2 3B, Qwen3 4B
and StarCoder2 3B (a code-completion model: it doesn't chat). They are the same files the previous
build validated, fetched again by sha256 from Ollama's registry. A switch takes 15-60 s, during
which the assistant can't answer. Home Assistant and the ATHENA screen can switch too (sections 13, 14).

**Qwen3 8B Q4_K_M does not fit (tested 2026-12-15).** The file is in `/opt/sc/models` but its line in
`models.conf` is commented out. Why: on Tegra the GPU allocates through NvMap, which only takes pages
that are free at that moment. It does not reclaim page cache or swap other programs out. The model
needs a 4.4 GB weight buffer plus ~0.5 GB of KV and compute buffers. With sc-stt (Whisper on the GPU,
0.4 GB), sc-core and the media apps running, the Orin has ~4.9 GB free after dropping caches. With
the default `mmap` the load fills the page cache before the allocation (even 18 of 36 layers failed);
`--no-mmap --direct-io` gets the weights and a 3072-token KV cache in, but the compute buffer still
fails. A 2048-token attempt hung the board until the watchdog rebooted it. A last try after pausing Gods Eye, T3MP3ST and the desktop leftovers (+134 MB) failed on the weight buffer. Ways that could work:
Whisper on the CPU plus `--no-mmap --direct-io -c 3072`, a smaller quant (Q3_K_M, ~4.1 GB), or the
4B Instruct 2507 model. `sc-llm-room` (sc-llm's ExecStartPre) drops caches before every start and,
for a model bigger than the free RAM, tries to push idle pages to swap first.

### Newer models and NVIDIA's Jetson tools (`orin-models.sh`, 2026-12-19)

`deploy/v3/models.pins` lists newer models that fit under `SC_LLM_MEMORY` (3300m), pinned by size and
sha256; CI (`sc-models.yml`) downloads each one, checks the pin, loads it in llama-server at the image's
llama.cpp tag (b9066) with the Orin's flags and smoke-tests an answer and a tool call:
`qwen35-4b` (Qwen3.5 4B, unsloth Q4_K_M, 2.7 GB) and `qwen35-4b-uncensored` (HauhauCS's uncensored
Qwen3.5 4B, Q4_K_M, 2.7 GB). Qwen3.5 keeps a KV cache in only 8 of its 32 layers (the rest are Gated
DeltaNet), so its context costs a fraction of Qwen3 4B's. Not taken: NVIDIA Nemotron 3.5 Bolt E4B
(6.2 GB at Q4_K_M) and E2B (4.1 GB), Gemma 4 E4B (3.5 GB at 2-bit), Nanbeige 4.3 3B (needs a newer
llama.cpp than any r36.4 image). The default is unchanged; `sc-model use` switches as before.
```sh
cd /mnt/orin-ai/sentient-core && git pull
sudo bash deploy/v3/orin-models.sh --dry-run add   # what it would fetch and list
sudo bash deploy/v3/orin-models.sh add             # fetch to /mnt/orin-ai/models/gguf, hardlink, list
sudo bash deploy/v3/orin-models.sh bench           # each model on the GPU: answer, tool call, tok/s, RAM;
                                                   # puts the loaded model back
sudo bash deploy/v3/orin-models.sh audit           # read-only NVIDIA memory audit, flag advice, headless plan
sudo bash deploy/v3/orin-models.sh tune            # NVIDIA's --no-mmap advice, kept only if it measurably helps
sudo bash deploy/v3/orin-models.sh undo            # newest add/tune backup back
```
The NVIDIA tools are NVIDIA's own Jetson skills, vendored unchanged in `tools/nvidia-skills`
(Apache-2.0; see its README). Headless mode (desktop off at boot) is planned by `audit` but never applied.

## 12. Speech for the avatar (`/v1/audio/speech`)

ATHENA's lip sync follows the audio it plays, so the avatar needs speech from sc-core.
sc-core serves OpenAI's `/v1/audio/speech` with the same Piper voice as sc-voice when
`tts_voice` is set in `/etc/sc/sc.toml` (off otherwise):
```toml
tts_voice = "/opt/sc/models/piper/en_GB-alba-medium.onnx"
```
Any requested format is answered with WAV (`pcm` gives raw 16-bit). Same token scopes as chat.

## 13. ATHENA: the Orin's one screen (`sc-avatar`)

`sc-avatar` serves ATHENA on plain HTTP, port 8780 (and HTTPS on 8781, section 17): Cortana's 3D
avatar with lip sync and the chat, in one page. Since the 2026-12-17 rework (below) the Orin's apps
are on KEEP's Orin tab, not here. It replaced the
AIRI page on 2026-12-15 (Jack: rebuild the old ATHENA screen "with a better model"); `/airi/` now
redirects to `/`. KEEP in Home Assistant stays the house dashboard: ATHENA links to KEEP's Orin tab
(`SC_AVATAR_KEEP`) and KEEP's Orin tab opens ATHENA, so there is one screen for each job.
```sh
sudo deploy/v3/install.sh --avatar --model-picker   # sc-avatar.service; needs tts_voice (section 12)
```
Open `http://<orin>:8780/`. The page is `sc/avatar/web/` and needs nothing from the internet:
three.js 0.170 (MIT) and the model are vendored there.

* **Avatar:** `models/lillith.vrm` by default: "Lillith - Alt Bane" by ChaoticBlossoms (VRoid Hub,
  licence: everyone, modification and redistribution allowed, no credit required), textures halved by
  `tools/vrma/vrm_light.py` (26 MB -> 15 MB, 7.7 MB gzipped). Rendered with three-vrm 3.6.1 (MIT):
  MToon shading, spring-bone hair, eyes on the camera, an idle loop and a talking loop while she
  speaks. Also shipped: "Vita" (VRoid Project sample, CC0, 7 MB) and the old ATHENA screen's
  Athena GLB (CC0). Any `.vrm` or `.glb` put in `models/` is offered too.
* **Changing avatar:** Settings › Avatar shows every avatar (picture from its VRM
  metadata, size, licence on hover). Tapping one swaps it in place: the browser frees the old model
  (meshes, textures, moves) before loading the new one, so only one is ever held, and the 3D model
  lives in the viewing browser, not in the Orin's RAM. sc-avatar streams big files from disk instead
  of caching them, so more avatars cost NVMe space, not memory. The choice is kept on the Orin
  (`/mnt/orin-ai/sc-avatar/choice.json`), so every screen opens with it. **Add avatar (.vrm)** takes
  a VRM downloaded from VRoid Hub or elsewhere: it is refused unless its licence lets anyone use it as
  an avatar; when the licence allows edits and the file is over 12 MB, the browser scales textures
  over 1024 px down first (the Orin's WiFi is slow); it is stored in `/mnt/orin-ai/sc-avatar/avatars`
  (up to 12, 120 MB each) and can be removed from the same panel. Switching between a VRM and the
  GLB reloads the page (different lighting).
* **Moves** (`moves/*.vrma`, VRM Animation): jump, raise arms, kneel, sit, wave, dance, turn around,
  blow a kiss, nod, crouch, fold arms, cast a spell, plus the idle and talking loops. Say or type the
  move ("jump!", "can you kneel?", "turn around"): the page plays it at once and tells Cortana with
  that turn ("(Note from the ATHENA screen, for you only: ...)"), so she plays along; a move that
  doesn't exist ("do a backflip") gets a playful refusal and an offer of one that does. The words for
  each move are in `moves/moves.json`; a `.vrma` dropped into `moves/` (from VRoid Hub, BOOTH, or
  made in a tool) is offered on the next page load, with its file name as the word. Settings › Moves plays them by tap. Most clips are Quaternius's Universal Animation Library 1+2 (CC0)
  retargeted by `node tools/vrma/build_moves.mjs UAL1.glb UAL2.glb` (the zips are on OpenGameArt);
  wave, raise arms, turn around and blow a kiss are keyframed over the idle (`tools/vrma/motion.mjs`).
  Every move is fitted to Lillith's skeleton so her feet stay on the floor; the jump is built from
  Jump_Start / Jump_Loop / Jump_Land as a crouch, a push-off timed to the take-off speed, about half
  a second of real flight (about 30 cm up) and a landing that slows into the squat.
  `node tools/vrma/refine_moves.mjs` applies the same clean-up to existing files,
  `node tools/vrma/preview.mjs moves/jump.vrma jump.svg` draws a stick-figure contact sheet, and
  `tests/sc/test_avatar_moves.py` checks feet, airtime, loop seams and snaps on Lillith's skeleton.
  To put a new page or reworked moves on the Orin without reinstalling: `sudo bash
  deploy/v3/athena-update.sh` (backup, copy, restart sc-avatar only; `rollback` undoes it). Moves are
  revalidated on every page load (ETag), so a reworked move shows on the next reload.
* **Lip sync** (`lipsync.mjs`; on a VRM the five mouth shapes are capped, `MOUTH_CAP` in avatar.mjs,
  so the lower teeth barely show even at full volume): each reply sentence is fetched from sc-core's `/v1/audio/speech`
  (the same Piper voice as the speakerphone) while the reply is still streaming, decoded, and
  analysed every 10 ms (loudness and four frequency bands → jaw opening plus aa/E/I/O/U,
  SS/CH/FF for hiss, PP for a closure before a burst). The mouth track is computed before the
  sentence plays, so it is in step with the audio clock.
* **Chat:** `/api/chat` → sc-core `/v1/chat/completions` (streamed) with `SC_AVATAR_USER`'s token
  (default `jack`; the screen shares that person's memory). The page keeps the last 16 turns in the
  browser and sends no system prompt (sc-avatar drops one if sent): sc-core's persona applies.
* **Model picker:** `/api/models` → sc-model-picker's loopback API (`SC_AVATAR_PICKER`,
  127.0.0.1:8773), the same picker as Home Assistant's `select.orin_model` (section 14).
* **Orin status:** `/api/apps` runs sc-apps' probes (cached 15 s) over the same list as KEEP, so both
  give the same count; Settings shows only the summary. `/api/status`: sc-core up, RAM, temperature
  and GPU load (`gpu_pct`, from the Tegra GPU's sysfs `load`), shown in the top bar.

**The 2026-12-17 rework** (Jack: ATHENA "isn't up to a standard that will work well for me"; he chose
Cortana only, one dark theme shared with KEEP, one HTTPS address). The avatar fills the screen, the chat
sits over it with a hold-to-talk mic (tap to start and tap to stop works too), and everything else is in
one Settings sheet. Dark graphite, cyan `#70e2ff` as the only accent, no emoji. While the avatar
downloads its picture shows. The first load clears the old AIRI page's ~170 browser keys and the old
chat log (`athena.history.v1`). Put it on the Orin with
```sh
sudo bash deploy/v3/athena-rework.sh --dry-run   # then without --dry-run; `rollback` undoes all of it
```
which runs `athena-update.sh` for the page and also: installs `sc/apps.py` and `sc/agent.py`; gets a
Tailscale certificate (`tailscale cert`, needs HTTPS turned on in the tailnet's admin page) and sets
`SC_AVATAR_URL=https://<orin>.<tailnet>.ts.net:8781/`, so every page load goes to that one address
(`?here` keeps a device without Tailscale on the LAN address), renewed weekly by
`sc-avatar-cert.timer`; turns sc-voice off until a USB sound card is plugged in
(`deploy/v3/voice/99-sc-voice.rules` starts it; `install.sh --voice` would enable it at boot again);
and removes sc-feed (1312 WIRE). sc-apps retires the avatar_mic, Gods Eye, T3MP3ST and WIRE entities in
Home Assistant (an empty retained discovery config deletes them); apps that moved off the Orin go in
`/etc/sc/apps.hide`, one id per line. A failed check after the restart rolls everything back.

The page never holds a token, and only `/api/` above is reachable. Files carry an ETag and text is
gzipped, so after the first visit (2.1 MB) a reload costs a few 304s over the Orin's slow WiFi.
Check it from a PC: `node nanob-cutover/athena_check.mjs http://192.168.1.160:8780/ OUTDIR --gpu --say "…"`
(`--mobile` for a phone-sized screen, `--mic file.wav` on the https address for the microphone).

## 14. Model picker in Home Assistant (`sc-model-picker`)

`select.orin_model` in Home Assistant lists the models in `/etc/sc/models.conf` whose file is
present; choosing one runs `sc-model use` (section 11). `sensor.orin_model_status` says
`Ready`, `Switching to ...` or why a switch failed. It goes over MQTT discovery: the Orin's
mosquitto, then its bridge to Home Assistant's broker. Add these to the bridge's connection
(nano-desktop: `/etc/mosquitto/conf.d/ha-bridge.conf`) and restart mosquitto:
```
topic sc/state/# out 1
topic sc/cmd/# in 1
topic homeassistant/select/sc_orin/# out 1
topic homeassistant/sensor/sc_orin/# out 1
topic homeassistant/binary_sensor/sc_orin/# out 1
```
```sh
sudo deploy/v3/install.sh --model-picker    # MQTT user sc-model (/etc/sc/model-picker.env), the units
```

`--model-picker` also installs `sc-apps`, which checks every 30 s whether each Orin app is up
(web apps: an HTTP request on 127.0.0.1, any answer below 500 counts; background services:
`systemctl is-active`) and publishes `binary_sensor.orin_app_<id>` (attributes detail, url)
and `sensor.orin_apps_up` ("19 of 19 up") with the same MQTT login. sc-sdr and sc-feed count
as idle on purpose, not down. KEEP's Orin tab (Jack only) shows them and opens each app inside
KEEP; `nanob-cutover/iframe_check.mjs` checks each app loads in a frame the way KEEP embeds it.
The list of apps is `APPS` in `sc/apps.py`.

sc-model-picker also answers on loopback HTTP (`SC_PICKER_HTTP`, 127.0.0.1:8773): `GET /models`
and `POST /use {"id": ...}`. That is how the ATHENA screen switches models (section 13). Both go
through the same picker, so a switch from either side shows on the other, and a second choice made
during a switch waits for it.


## 15. Cortana controls the house (KEEP) and has senses (`home_control`, `senses`)

Everything goes over MQTT: sc-core talks to the Orin's own mosquitto, whose bridge to Home
Assistant's broker carries these topics (`/etc/mosquitto/conf.d/ha-bridge.conf`):

```
topic sc/home/cmd out 1          # Cortana's commands
topic sc/home/refresh out 1      # "send the catalog again"
topic sc/home/catalog in 1       # what KEEP lets her control (retained)
topic sc/home/result in 1        # what Home Assistant did
topic sentient/sensor/vision/# in 0   # pi1's camera detections
topic rtl_433/# in 0                  # Home Assistant's rtl_433 app (RTL-SDR)
```

`sudo deploy/v3/install.sh --house` adds the MQTT user `sc-core` (`/etc/sc/mqtt.env`, root 0600,
read by sc-core.service). Then in `/etc/sc/sc.toml`: `home_control = true`, `senses = true`.

**House** (`sc/home.py`): KEEP's automation "KEEP Cortana: publish what she can control" publishes
the catalog: KEEP's scripts (`script.keep_*`, not *find radio sensors*), House Mode, media players
in a room or on KEEP's pages, lights in a room. Commands are found by rules, not by the model: a
scene by name ("movie mode", "goodnight"), "set the house to away", "pause the TV", "mute the
lounge tv", "volume on party time to 30", "turn on the lounge lamp", "play Aliens on Kodi"
(KEEP's movie script), "suggest a movie". Questions never run anything. "KEEP Cortana: run her
commands" re-checks the entity and the action, runs it and answers; Cortana is told what Home
Assistant said, under "Just now in the house", so she reports what happened. Commands are not
stored as memories.

**Senses** (`sc/senses.py`): a few lines in every prompt: what the camera sees now and saw in the
last 30 minutes (confidence 0.5 and up), what the radio heard in the last hour, and plainly when
a source is quiet. pi1's detector publishes to Home Assistant's broker (`MQTT_BROKER`, default
192.168.1.143; `MQTT_USER`/`MQTT_PASS` from its service's environment).

## 16. ORACLE, the crystal ball (`sc-oracle`)

The ESP32-C3 ball speaks MQTT to Home Assistant's broker; the bridge already carries
`orin/oracle/#` in and `orin-ai/#` out. `sc-oracle.service` answers requests on `orin/oracle/#`
(JSON `{"id", "mode": "fortune"|"answer"|"yesno", "seeker", "question"}` or plain text) on
`orin-ai/oracle/answer` with the old engine's fields, plus `state` and `status`. Answers come from
sc-core's background lane (token line `oracle background <token>` in `/etc/sc/tokens`): the loaded
model, people first. If sc-core can't answer in 60 s the ball gets a fixed answer
(`"source": "fallback"`). Home Assistant's "Oracle engine (Orin)" device shows it.

## 17. HTTPS for the avatar: the microphone (`SC_AVATAR_TLS_PORT`)

```
sudo deploy/v3/make-cert.sh 192.168.1.160 nano-desktop nano-desktop.lan
sudo systemctl restart sc-avatar
```

sc-avatar then also serves https://192.168.1.160:8781/ (plain http://…:8780 keeps working).
Install the CA once per device: open http://192.168.1.160:8780/ca.crt and trust it (Android:
Settings › Security › Encryption & credentials › Install a certificate › CA certificate; Windows:
double-click › Install › Local Machine › Trusted Root Certification Authorities). On HTTPS ATHENA's
🎙 button records; the audio goes to `/api/transcribe` → ffmpeg → sc-stt, and the words are sent as a message.

## 18. Cortana is Home Assistant's conversation agent (`sc-agent`, `sc-wyoming`)

Home Assistant talks to Cortana with its built-in **Ollama** integration: `sc-agent` serves the
Ollama API on `:11434` (only to Home Assistant's Pi and loopback) and turns each request into a
streamed sc-core turn as `SC_AGENT_USER` (jack), so Assist and KEEP share her persona, household
memory and house control with voice and the avatar. Only the latest user message goes through;
sc-core keeps the history. `sc-wyoming` gives Home Assistant the Orin's Whisper (`sc-stt`) as a
Wyoming speech-to-text on `:10300`, so Assist hears whole sentences.

In Home Assistant: Ollama entry `http://192.168.1.160:11434` with a conversation agent "Cortana"
(model `cortana:latest`, no AI tools, history 0); Wyoming entry `192.168.1.160:10300`
(`stt.sc_stt`); Assist pipeline **Cortana** (Cortana + sc-stt + Piper en_GB cori) is preferred.

Measured 2026-12-14 on Gemma 4 E2B, before Qwen3 4B became the default (no figure yet for Qwen3 4B): first token 0.2 s; sc-voice's first spoken chunk ready 0.5 s
and synthesised 0.2 s later (first audio ~0.7 s). Closing the stream cancels the turn.

## 19. Media tools (`media_tools`)

`sc/media.py` turns requests into tool calls: rules first, then (for requests that clearly want
media but match no rule) the model picks a tool from a fixed JSON schema (`media_router`).

| Tool | Where it runs |
|---|---|
| `spotify` | KEEP script `keep_cortana_media`: Alexa text command "play … on Spotify" on an Echo (Party Time by default; bathroom, bedroom, upstairs, echo pop, home theatre by name). Needs Spotify linked in the Alexa app. |
| `tv_app` | same script: `media_player.select_source` on the LG once the LG webOS TV integration is paired; until then she says so. |
| `jellyfin` | searched on the Orin (`jellyfin_url`, key in `/etc/sc/jellyfin.key`); the next unwatched episode for a show; played with `play_url` on the LG (cast), Kodi or the Play Room TV, or pushed to the Samsung by DLNA (`dlna_renderer`). A film not in the Orin archive falls back to Jellyfin. |
| `movie` | KEEP's `keep_play_movie` (the Orin archive), as before. |

## 20. Radio and network (`sc-sdr`, `sc-net`)

`sc-sdr` runs rtl_433 when an RTL-SDR dongle is plugged into the Orin (udev starts it,
`deploy/v3/sdr/`; the DVB driver is blacklisted) and publishes `rtl_433/orin/*`, bridged to Home
Assistant (`topic rtl_433/orin/# out 0`). To register sensors in Home Assistant, start the
rtl_433 MQTT Auto Discovery app for a while, as its docs advise. `sc-net` publishes the Orin's
traffic (Wi-Fi, Tailscale, per service, top peers) as `sensor.orin_network_*`, shown on KEEP's
House view; it counts with its own iptables chains (no target, RETURN: it never drops).

## 21. Cortana's mind: facts, her own notes, decisions, heartbeat (`mind`, `decide`, `heartbeat`)

Built into sc-core, using the one loaded model on the background lane: it runs only while nobody
is talking, any voice or chat turn pre-empts it, and it adds no model, service or RAM.

* **Facts** (`sc/facts.py`, `sc/mind.py`): five minutes after a conversation goes quiet, what people
  said (never her own replies) is turned into short facts: added, updated or retired with
  grammar-constrained JSON. Nothing is erased: an update supersedes the old fact and keeps the chain,
  so a bad one can be undone. Same privacy rule as memories: a fact is shown only to a conversation
  whose people all heard what it came from.
* **Person block**: when someone is alone with her, their top 12 facts go in the prompt (no model).
* **Her own notes** (`self` block): at 3 AM she may revise her notes on working with Jack, from the
  last day of one-on-one talks only. At most 3 lines change a night, 700 characters in all, lines
  that would drop her rules are refused, and every version is kept.
* **"Forget that ..."**: retires the closest fact the speaker can see, and tells them which.
* **Decide** (`sc/agency.py`): indirect asks the rules don't parse ("it's too dark in here", "I'm
  off to bed") get one model call that picks ONE action from KEEP's catalog, or nothing. It still
  goes through KEEP's automation, so KEEP stays the allowlist and Home Assistant confirms it.
* **Heartbeat**: every 30 minutes from 8 AM to 10 PM, while idle, she looks at the time, the house
  and the senses plus `personality/heartbeat.md`, and usually says nothing. At most 4 notices a day,
  published on MQTT `sc/cortana/notice` (`{"text": ..., "ts": ...}`). She acts by herself only on
  tool ids listed in `heartbeat_actions` (empty by default; section 26). No private facts go into it.

Learning from use (`sc/learn.py`, `learn = true`, since 2026-12-16), the parts of Hermes Agent that
fit a 4B model with a 4096-token context. No tool calls (small models claim saves they never make):
the background lane returns grammar-constrained JSON and the code saves it.

* **Lessons from corrections** (Hermes skills): when Jack corrects her one-on-one ("too long, just
  the high and if it'll rain"), she distils one short rule and when it applies. A near-duplicate
  replaces the older rule (kept, retired). When Jack is alone with her, pinned lessons plus the 3
  closest to what he just said go in the prompt; each use is counted.
* **Diary of past talks** (Hermes session search): a quiet session with 3+ user lines gets a
  one- or two-sentence summary (full-text search + embedding). When someone asks about the past
  ("what did we say about the TV last week?"), the 2 closest summaries they're allowed to see go in
  the prompt with their dates (1 for voice). Same privacy rule as memories.
* **Nightly tidy** (Hermes curator), no model: after the 3 AM reflection, lessons unused for 60
  days are retired and the list is capped at 40. Pinned lessons are never touched; retired ones can
  be restored. Facts and diary entries are never deleted.

Show the notices in Home Assistant (bridged MQTT), for example:

```yaml
alias: Cortana notice
triggers:
  - trigger: mqtt
    topic: sc/cortana/notice
actions:
  - action: persistent_notification.create
    data:
      title: Cortana
      message: "{{ trigger.payload_json.text }}"
mode: queued
```

API (a `chat` token; you see only your own facts, and only the owner sees her notes):
`GET /v1/mind` (facts, diary; for the owner also her notes and lessons),
`POST /v1/mind/facts/{id}/forget`, `POST /v1/mind/facts/{id}/restore`,
`POST /v1/mind/self/rollback/{version}`, `POST /v1/mind/lessons/{id}/forget|restore|pin|unpin` (owner).

Install on a running Orin with `sudo bash deploy/v3/cortana-upgrade.sh` (backup, install, stop the
old stack and Gods Eye / T3MP3ST if still running, Qwen3 4B Instruct as the default model, restart
sc-core only, health check, automatic rollback on failure). `--dry-run` shows the plan; `status`
shows the state; `rollback` undoes it. The database only gains tables (schema version unchanged),
so the previous build still opens it. It also stops sc-core for a moment to take the acceptance-test
lines out of her memory with `tools/sc_mind_clean.py` (its own backup first; `--keep-test-data`
skips it; `rollback --with-db` puts them back). `sc_mind_clean.py --show` prints what she remembers.

**Purging test facts everywhere (16 Dec).** Word-for-word matching missed paraphrases and her own replies
that repeated them, so `deploy/v3/cortana-purge.sh` (with `--dry-run`, `check`, `rollback`) removes them by
their words from every store: chat log, memories, facts, her notes, lessons, diary, and the speech hint.
It also stops facts going into greetings (the full list only when Jack asks about himself; other facts
by relevance), and makes ATHENA's New chat start fresh instead of replaying sc-core's last half hour.
`sudo bash deploy/v3/cortana-purge.sh check` exits 0 only when nothing is left.

## 22. Cortana's harness: tools, checks, skills, timers, notes, offline library (`agent`, `work`)

The model is the same; what's around it is new (`sc/harness.py`, `sc/tools.py`, `sc/workspace.py`,
`sc/knowledge.py`, `sc/jobs.py`, `sc/context.py`):

* **Rules first, model second.** Clock, dates, sums, conversions, timers, notes, house state and memory
  lookups are answered by plain code when the question is clear (no model call). Otherwise a short
  plan/act loop runs: each step is JSON forced by a grammar (`response_format` json_schema), one tool
  per step, with step and time limits per kind (voice 2 steps/10 s, chat 4/45 s, background 6/140 s).
* **Tools:** `clock`, `calc` (safe, no eval), `convert`, `house_state`, `house_do`, `timer`, `note`,
  `recall`, `lookup`, `later` (hands a question to the idle lane and tells you when it's answered).
* **Says she doesn't know.** Her reply gets a "What you found just now" block; anything that failed
  or found nothing tells her to say so rather than guess, and figures in her reply are checked
  against what the tools returned (logged when they differ).
* **Skills:** when a multi-step answer works, the idle lane writes it down as a skill and reuses it for
  similar questions; skills that keep failing retire themselves. `GET /v1/work` lists them,
  `POST /v1/work/skills/{id}/forget` drops one.
* **Timers and notes** are per person, ring through MQTT `sc/cortana/notice` (the "Cortana notice"
  automation speaks them), and survive restarts.
* **Context:** the prompt is fitted to `llm_ctx` (4096), dropping the least useful parts first; long
  talks get a running summary.
* **Offline library:** text files (.md .txt .html .pdf ...) in `knowledge_dirs`, ZIM files in
  `knowledge_zims` (needs `pip install libzim`), or a running kiwix-serve at `kiwix_url`. Whatever
  exists is used; nothing is downloaded. Drop your own notes and manuals into `/mnt/orin-ai/library`.

New tables only (notes, timers, skills, jobs, summaries), so rolling back to the old code still opens
the database. `python -m sc.evals --gate` runs 40 tasks the old way and with the harness against the
loaded model and fails if the harness scores under 75 %, is slower than 12 s for half the voice
questions, or does worse than the old way.

**One run for everything (16 Dec):** `deploy/v3/cortana-everything.sh` does the memory purge and new
code (cortana-purge.sh), the ATHENA avatars (athena-update.sh), the library drop-in, the eval gate,
then a final check that ends `RESULT: PASS` or `RESULT: FAIL`:

    cd /mnt/orin-ai/sentient-core && git fetch && git checkout cortana-learns && git pull
    sudo bash deploy/v3/cortana-everything.sh --dry-run
    sudo bash deploy/v3/cortana-everything.sh
    sudo bash deploy/v3/cortana-everything.sh rollback     # undo all of it

Any failure rolls everything back, except a failed eval gate: then the purge and avatars stay and the
harness is switched off with a drop-in (`sc-core.service.d/61-cortana-harness-off.conf`).

The run and `rollback` re-start themselves in their own session, so a dropped SSH connection (a phone
going to sleep) doesn't stop them: the terminal only watches the log, and Ctrl+C stops the watching.
Reconnect and `tail -f /mnt/orin-ai/backups/cortana-everything/latest.log` to see where it's up to.
Stopping the run itself (`kill` on its pid) rolls everything back once the current step ends. A run
killed hard (power cut, `kill -9`, or the first version of this script losing its session) leaves its
run folder unfinished: the next run refuses to start until `rollback` has undone it, and `rollback`
always leaves sc-core running.

## 23. Speak through any speaker (`speak`)

"Tell the lounge dinner's ready" works by
rules first (`sc/speak.py`), like media: say/tell/announce plus a room reusing
`sc/media.py` SPEAKERS (bathroom, bedroom/downstairs, upstairs, echo pop/my room,
home theatre, lounge/living room/everywhere/party; no room means
`speak_default_room`, lounge). Questions never speak ("what did you say in the
lounge?", "tell me a joke"). The typed `speak` tool (enum of rooms) covers phrasing
the rules miss; the message is still checked in code and by KEEP.

Speech is rendered in Home Assistant, not on the Orin: sc-core sends one
`sc/home/cmd` command for `script.keep_cortana_speak` with
`{target, text, speak_via, volume, room}`, KEEP's automation re-checks it, the
script branches on `speak_via`, and the result returns on `sc/home/result`. She
reports what Home Assistant actually said: an unplugged or unavailable speaker is
"didn't answer", an unconfirmed send is said as unconfirmed, and without the script
in KEEP's catalog she says speaking isn't set up and sends nothing.

| `speak_via` | How | Voice |
|---|---|---|
| `alexa` (default, Echoes) | Alexa Media Player announce (`notify.alexa_media_*`, `type: announce`) | Alexa's — Echoes cannot play arbitrary audio, so Piper cannot reach them |
| `tts` | HA `tts.speak` with Piper to a player that supports arbitrary audio | Cortana's Piper voice (set HA Piper to en_GB-alba to match the local loop; Assist's cori differs) |
| `announce` | `media_player.play_media`, Piper TTS media source, `announce: true` | Piper, ducking/pausing and resuming where the player supports it |

Per-speaker strategy is config: `speak_via = ["lounge:tts"]` in `sc.toml`
(unlisted rooms use `alexa`). Guardrails are in code before anything is sent:
proactive speech (her own notices) only 08:00–22:00 (`speak_active_hours`), at
most 4 a day (`speak_proactive_max_per_day`, shared with the heartbeat's budget in
spirit), and not when presence says nobody is home — presence isn't published yet
(Phase 6), so unknown presence allows and known-away blocks. A message a person
dictated speaks when asked, at any hour; timers and genuine alerts
(`priority: high`) are exempt from the hours and the cap. Volume is capped
(`speak_volume_cap`, per-room `speak_volume_caps`), messages over
`speak_max_chars` (240) are refused rather than truncated, and a per-room rate
limit (`speak_min_interval_s`) stops a looping job chanting at the house. The
speak daily count and rate limit are RAM-only: a restart resets them. (The
heartbeat's own cap and don't-repeat list persist in SQLite since section 26,
and heartbeat speech must pass both caps.)

Notices (`sc/cortana/notice`) now carry `kind`, `room`, `priority`, `speak`,
`target`, `speak_via` and `volume` alongside `text`/`ts`/`by`. The HA automation
in `deploy/home-assistant/automation.cortana_notice.yaml` always shows a
persistent notification and speaks the notice in its room only when `speak` is
true, re-checking quiet hours and `person.jack` presence there. The bridge must
carry the topic (`topic sc/cortana/notice out 1`, section 15) or notices never
reach HA. KEEP's side — the script, the speaker allowlist, the catalog/command
fragments and the install order — is paste-ready in `deploy/home-assistant/`.

**Verify live (spike, record results here):** per speaker, Alexa announce
duck/resume with music playing; whether `media_player.lounge_party_time` (a group)
announces to all members or misbehaves; announce volume at night (the script does
not set Echo volume); the real `notify.alexa_media_*` entity ids and Piper TTS
entity; for any `tts`/`announce` room, Piper playback, ducking and the volume cap.
Acceptance: from voice and Assist, announce to two rooms; music ducks and resumes;
at 23:00 a proactive notice does not speak; an unplugged speaker is reported as
not answering.

## 24. Movie/TV requests (`requests`)

"Download Dune Part Two" works by rules first (`sc/requests.py`), like media and
speak: download/get/grab/request plus a title, optional year ("Heat from 1995"),
"the new one", a season for TV ("Severance season 2", "the latest season of
Severance"), and a room for the ready announcement ("...and tell the bathroom
when it's ready"). Questions never download ("can you download movies?" is a
question about ability), and only the owner (`requests_owner`, default
`mind_owner`) may ask. The typed `request_media` tool and the media router's
`request` tool cover phrasing the rules miss; both land in the same flow.

The flow, all in code: Jellyfin is searched first and an already-owned title is
offered for playback instead of downloaded again. Otherwise Radarr
(`radarr_url`, default `http://127.0.0.1:7878`) and/or Sonarr (`sonarr_url`,
default `http://127.0.0.1:8989`) lookup candidates are ranked in code (exact
title, the year asked for, popularity) — the model never picks from raw JSON.
Every download is confirmed first: one clear match is echoed back with title,
year, quality profile, root folder and the size cap; close matches (same title,
different years) are offered as a list to pick from by year or number. The
confirmation is a pending action in SQLite (`pending_actions`): the next
yes/no/choice from the same person within `requests_confirm_expiry_s` (300 s)
resolves it, any other turn from that person cancels it, and a late yes after
expiry is told it expired. Nothing is added without that yes.

On yes, the title is added with the quality profile and root folder pinned in
`sc.toml` (`radarr_quality_profile_id` / `radarr_root_folder`, Sonarr
equivalents), `monitored` and search-on-add; series monitor the latest season
(or the season asked for) and announce on the first episode ready. Left unpinned
(profile `0`, root `""`), the first profile/root folder Radarr/Sonarr reports is
used and logged loudly (`journalctl -u sc-core | grep "not pinned"`) so it can
be pinned — pin them; that log line is the discovery step, not the steady
state. A hard cap (`requests_max_size_gb`, 25) refuses a title whose known size
is over it before adding, a free-space check via the Arr diskspace API refuses
when under 2 GB is free where the root folder lives, and a download that turns
out over the cap once grabbed is reported plainly. She never deletes media and
never silently retries with a different quality or title; failures say what
happened and what Jack can do.

A watch record (`request_watches`) is then polled by a dedicated watcher beside
the timer Clock — queue plus item/episode state every `requests_poll_s` (45 s,
backing off per watch), no model calls while waiting, `requests_deadline_h`
(24) deadline, stall detection (`requests_stall_h`, 6). Watches and pending
actions survive sc-core restarts. Exactly one terminal notice is sent per watch
(claimed in SQLite before publishing): ready, failed, stalled, too big, or
deadline. The notice (`sc/cortana/notice`, `kind: download_ready` /
`download_failed`, with `owner` and `room`) is spoken in the requested room
(`requests_room`, default `speak_default_room`) only when the section 23 speak
guardrails allow (active hours, daily cap, presence, script in KEEP's catalog);
otherwise it is a persistent notification only. No new Home Assistant YAML is
needed beyond section 23. Optional later (Phase 8): a dashboard "Downloading"
sensor fed from Radarr/Jellyfin state; nothing here depends on it.

**Setup (Jack, once):** in Radarr and Sonarr, Settings → General → API Key;
save each key as the only line of `/etc/sc/radarr.key` and `/etc/sc/sonarr.key`,
mode `0600`, owned by the user sc-core runs as. Confirm the quality profile ids
and root folders in each UI and pin them in `sc.toml` (see `sc.toml.example`).
Until the key files exist she says requests aren't set up and downloads nothing.

**Verify live — the big unknown:** whether Radarr's library, Jellyfin-on-ATHENA's
library and KEEP's Orin movie archive (`script.keep_play_movie`) are the same
files. Until that is confirmed, `requests_jellyfin_refresh = true` (default)
keeps "ready" honest: on `hasFile` she asks Jellyfin to rescan
(`POST /Library/Refresh`) and verifies the title is findable before announcing
"say play it"; if Jellyfin still can't see it after 30 minutes she says exactly
that instead. If the libraries turn out to be separate, either point
Radarr/Sonarr root folders at the library Jellyfin serves, or set
`requests_jellyfin_refresh = false` and accept "downloaded" as ready. Also
verify live: Radarr/Sonarr versions and v3 API shape (lookup/add/queue fields,
Sonarr `monitor: latestSeason` / explicit-season `seasons[].monitored` with
`monitor: skip`), free disk space where root folders live, LAN binding of
Radarr/Sonarr, and that Assist/avatar identity collapse to Jack is acceptable
before downloads go live — "Jack confirmed it" has to mean Jack (capability
plan section 7.7). Acceptance: request a real film by voice, confirm, watch it
appear in Radarr, get the spoken ready announcement, say "play it"; request a
film already owned and be offered playback; "download Heat" then "the 1995 one"
adds the 1995 film.

## 25. Generic task registry (`sc/tasks.py`)

Everything she can do as a task is one declarative record in `sc/tasks.py`:
name, router description, arg schema, tier (`auto` just do it, `confirm`
echo back and wait for a yes, `never` not offered to the model at all), who
may ask (`owner` / `household` / `anyone`), executor (KEEP script, catalog
action, Orin API, or a python handler), monitor spec, completion notice and
room default. Execution is uniform: rules parse first (the Phase 1/2 parsers
stay as front-ends), then enabled/tier/who/arg checks in code, then a
pending-action confirmation when the tier says confirm, then the executor,
then the honest note the reply is built from. The model router's tool enum
(`sc/tools.py`), the harness routes (`sc/harness.py`), her capabilities line
(`sc/persona.py`) and the house description (`sc/home.py`) are all generated
from the registry: she only claims a task that is registered, enabled, for
the person asking, and whose executor is actually there (KEEP script in the
catalog, Radarr/Sonarr configured). KEEP's automation remains the second
allowlist gate in Home Assistant.

Migrated without behaviour change: `speak` (auto, anyone — tighten with
`tasks_who = ["speak:household"]` if guests shouldn't), `request_media`
(confirm, owner; it keeps its own title-echo confirmation and download watch
inside `sc/requests.py`), and `house_scene` (auto, anyone; catalog scripts
that aren't tool scripts). Registered as never-tier, with no executor:
`unlock_door`, `disable_alarm`, `delete_media` — asked for by name she
refuses in words; the model is never offered them.

First new tasks, proving a capability is now data plus a KEEP script:

| Task | Ask | Tier / who | Executor |
|---|---|---|---|
| `shopping_add` | "add milk to the shopping list" | auto / household | `script.keep_shopping_add` `{item, by}` |
| `bins_reminder` | "remind the house about the bins" | auto / household | python: reads the bins entity from KEEP's catalog, speaks it via section 23 |
| `tapline_routine` | "run the morning routine on Tapline" | auto / household | `script.keep_tapline_routine` `{routine, by}` |

Tapline is auto, not confirm, deliberately: running a named routine is
reversible, household-gated, and the KEEP script allowlists routine names in
HA, where Tapline's main-only rule is enforced (the script asks HA's
conversation agent; sc-core never talks to Tapline directly). Bins has no
script: HA publishes a bins entity (e.g. `sensor.keep_bins`) whose state
reads as the reminder, and she speaks that state. No entity, or an
unavailable one, and she honestly says Home Assistant doesn't publish the
bins yet — she never invents which bin or which night. Until a task's KEEP
script is in the catalog she says it isn't set up and sends nothing, the
speak pattern. HA-side YAML and the add-a-task pattern are in
`deploy/home-assistant/` (README, "Adding a task").

Config (`sc.toml`, see `sc.toml.example`): `task_owner` (default
`requests_owner`, else `mind_owner` — jack), `task_household = ["amy", ...]`
(household tasks need people listed; unlisted token holders are guests,
anyone-tier only), `task_anyone` (named guests, for the record),
`tasks_disabled = ["tapline_routine"]` (not offered, not claimed, refused
honestly when asked), `tasks_enabled` (allowlist when non-empty; disabled
still wins), `tasks_who = ["speak:household"]` (per-task who override),
`tasks_confirm_expiry_s` (300). Unknown task names in config are a startup
error. The `speak` / `requests` flags still gate those two tasks. A generic
confirm-tier task reuses the `pending_actions` table from section 24: one
live confirmation per person, yes/no/other-turn rules and expiry identical,
and it never touches a download confirmation (or vice versa). `/healthz`
lists enabled/disabled tasks.

**Setup (Jack, once):** paste the two scripts and merge the catalog/command
fragments from `deploy/home-assistant/keep-task-snippets.yaml`; publish a
bins entity; set `task_household` in `sc.toml`; restart sc-core.

**Verify live:** the todo list entity id behind `script.keep_shopping_add`
(built-in Shopping List is usually `todo.shopping_list`); Tapline's exact
conversation sentence, agent id, routine allowlist, and that a refused
routine surfaces as a conversation error the script can fail on; what entity
already knows bin night, and its state wording. Acceptance: add one new
task end-to-end by registry entry + KEEP script only; disable a task in
config and she honestly says she can't do it; a guest asking for a household
task is refused; "unlock the front door" is refused and nothing is sent.

## 26. Heartbeat initiative with trusted actions (`heartbeat`)

The heartbeat (`sc/agency.py`) is her initiative within limits: every
`heartbeat_interval_s` (30 min) while idle, one grammar-constrained model call
chooses nothing, one short spoken-or-notified message, or one trusted action.
Silence is the normal answer; `personality/heartbeat.md` is the policy Jack
edits (download-ready, fire-ban tomorrow, bins night, Away-but-playing,
late-evening TV, forgotten morning lights, camera/radio alerts). What she sees:
time, the house, who is home (presence, below), fact sensors KEEP publishes
(bins/fire), senses, her open loops (timers due within a day, downloads running
or finished in the last day, research queued or finished — from SQLite, no
memories or facts), and what she already said or did today.

**Hours and cap.** Saying and acting have separate hours. Proactive speech is
08:00–22:00 (`heartbeat_say_hours`, defaulting to `speak_active_hours`), at most
4 says + trusted actions a day together (`heartbeat_max_per_day`), and
presence-gated: nobody home, or outside say hours, means the notice is a
persistent notification only, never speech. Acting runs inside
`heartbeat_act_hours` (default `heartbeat_active_hours`, 08:00–22:00); the tick
window is the union, so extending active + act hours to 23:30 lets a trusted
late-night pause fire at 22:30 while speech still stops at 22:00. The cap, the
said-today list and the acted-today list persist in SQLite (`heartbeat_state`),
so a restart neither resets the cap nor makes her repeat a notice or re-run the
same trusted action that day. (With `work = false` there is no workspace and
the state is RAM-only; she logs that loudly once.)

**Trusted actions are tool ids, and ship empty.** `heartbeat_actions` lists
exact tool ids — `pause:media_player.mami_minutes_tv`,
`light_off:light.lounge_lamp` — one action each. Trusting a TV entity used to
allow pause, quieter, resume and turn-off alike; a bare entity id from an
older config now trusts nothing and is logged with the fix. Only
quietening/stopping verbs can be trusted (`pause`, `quieter`, `off`,
`light_off`, `light_dim`); House Mode, scenes, heating and locks are never
heartbeat actions, whatever is listed, and KEEP's command re-check remains the
second allowlist gate. Before acting she refuses a catalog older than
`heartbeat_catalog_max_age_s` (300 s; KEEP republishes every minute) — acting
on stale state is how a pause lands on a TV someone just turned back on. A
trusted action is quiet: notification only (`kind: heartbeat_action`,
`speak: false`), never announced. Notices carry `kind`/`owner`/`priority`/
`room` (`heartbeat_owner` default `mind_owner`, `heartbeat_room` default
`speak_default_room`); the HA notice automation routes on them (section 23).

**Why the default is empty.** Acting unprompted on a fresh install — before
presence is published, before entity ids are checked against the live catalog,
before a week of notices has shown her judgement is welcome — is consequential
in a way noticing is not. So the recommended first list (pause the lounge TV
late-night, turn off forgotten lights in the morning; download-ready and
fire-ban are spoken notices, not actions) is ready to paste in
`sc.toml.example`, commented out, with the hours extension it needs. Paste it
only after checking every entity id against the live catalog: a wrong id is
inert (the tool is only offered when that entity is in the catalog in the right
state), but a right id for the wrong room is a surprise at 10:30 PM.

**The actions log, and "why did you do that?"** Every heartbeat say/action/
refusal and every `decide` choice is written to the `actions` table in the
workspace (ts, actor, person, intent, task/entity, result, why; kept 90 days).
"Why did you pause the TV?", "why did you say that?" and "what have you done
today?" are answered by rules from that record — the owner sees every action,
anyone else only actions that were for them — never from the model's memory of
itself. Full action writers (rules, tools, jobs) and the self-model loop are
Phase 7; this is the minimal writer heartbeat + decide share with it.

**Setup (Jack, once).** HA side is catalog data only (`deploy/home-assistant/`
Phase 4): publish `person.jack` presence (the "Jack is home" chip's entity)
and bins/fire fact sensors in KEEP's catalog; confirm the notice automation is
the live one. Then, when ready, paste the trusted list into `/etc/sc/sc.toml`
and restart sc-core. No new scripts, topics or HA branches: trusted actions
ride `sc/home/cmd` as ordinary catalog commands.

**Verify live:** the entity behind "Jack is home" and that `person.jack`
reports `home`/`not_home` (zone names are mapped in the catalog snippet);
which entities know bin night and tomorrow's fire danger/total fire ban; the
lounge TV and light entity ids before pasting the trusted list; catalog
republish cadence (must be well under the 5-minute freshness limit).
Acceptance: TV left playing in Away mode is mentioned once, not every 30
minutes; with the trusted list pasted, the late-evening pause fires quietly and
is logged; "why did you pause the TV?" is answered from the record; nobody home
means notification, not speech; restarting sc-core mid-day does not reset the
4/day cap or repeat a notice. Review a week of notices with Jack — annoyance
is checklist/config tuning, not code.

## 27. Senses and presence in every turn (`home_control`, `senses`)

She knows who is home and what the house is doing, without spending the
prompt budget saying nothing happened. Presence and occupancy ride KEEP's
existing catalog (`sc/home/catalog`); the senses keep their MQTT topics
(section 15). No new scripts, topics or services.

**Catalog contract** (`sc/home.py`). KEEP's publisher adds, beside `items`/
`mode`/`modes`:

```json
{"ts": 1766000000,
 "presence": {"jack": {"state": "home", "entity": "person.jack", "since": 1765996400},
              "amy": "not_home"},
 "occupancy": {"lounge": {"state": "on", "since": 1765999000}, "bedroom": "off"}}
```

`presence` is `person.jack` (+ household) first — the same entity behind the
dashboard's "Jack is home" chip, so chip and Cortana read one truth. Values
may be a bare state string or an object with `state`/`since`/`last_seen`/
`entity`; `person.*` catalog items count too. Only `home` is home:
`not_home` and zone names are away ("at Work"), `unknown`/`unavailable` are
honestly unknown — never quietly read as nobody home. `occupancy` is
optional and catalog-driven: publish it only for rooms that really have
occupancy sensors, keyed by the canonical speak rooms (lounge, bedroom,
bathroom, upstairs, echo pop, home theatre); `binary_sensor` items with
`device_class: occupancy` count too, motion sensors do not (motion is a
moment, occupancy is a state). `ts` is required: freshness checks are only
as honest as that field. The exact publisher fragment is in
`deploy/home-assistant/keep-integration-snippets.yaml` section 1. Debounce
flapping in HA (tracker settings / delayed helper); sc-core words a change
younger than `presence_debounce_s` (120 s) as just-arrived/just-left, but
cannot un-flap a tracker that toggles every minute.

**Every turn.** One presence line in "Right now" ("Home now: Jack is home;
Amy is away (last seen home 2 hours ago)."), rendered by one helper shared
with the heartbeat and the who's-home answer, so unknown/stale/just-changed
wording is identical everywhere. A catalog older than `presence_stale_s`
(300 s) is worded last-known with its age, never as now; the house block
spells out catalog age once it passes 3 minutes, and `/healthz` carries
`house: {catalog_age_s, anyone_home, occupied_rooms}` (counts/booleans, no
names). Occupancy, when published, is one line in the house block; when no
sensors exist it costs no tokens and claims nothing about rooms.

**"Who's home?"** Answered by rules from presence (`is Jack home?`, `is
anyone home?` too), never guessed from House Mode. Not published = "I don't
know who's home: Home Assistant doesn't publish presence to me yet — that
isn't the same as nobody being home." Presence is household data: the
owner and `task_household` members see it in conversation (all-participants
rule, like memories); a guest in the talk gets no presence line and a plain
refusal to who's-home, and the `house_state` tool applies the same gate.
Notices derived from presence carry a home/away/unknown summary and the
owner tag, never names or last-seen detail. HA persistent notifications are
visible to every HA user, so notice text itself must stay household-safe.

**Speech routing.** Her own notices (heartbeat) route to an occupied room
when fresh occupancy is known — preferred/default room if it's occupied,
else a shared room before a private one — and to the default room otherwise
(`room_reason` on the notice says why). A room a person named is never
rerouted, and occupancy only ever routes *toward* people: a clear reading
never refuses speech (sensors miss someone sitting still). Known-away still
blocks proactive speech; unknown still allows (Phase 1 behaviour); stale
presence is unknown, so a dead Home Assistant can't mute her forever or
route speech by hour-old occupancy. The HA notice automation's presence
second gate is household-wide: anyone home passes.

**Senses compaction** (`sc/senses.py`). `describe()` is change-only: one
quiet line normally ("Senses: camera pi1 sees nothing right now; radio last
heard …"), the full block only when a camera detection or radio alert
(door/motion/alarm packet — not weather chatter or passing tyre sensors) is
recent and hasn't already been described to that audience, or when the turn
asks about cameras/radio/sensors. A person standing in front of the camera
costs the full block once, then a compact "still sees" line; the heartbeat
tracks its own audience so it neither repeats itself nor spends a
conversation's detail. Smaller prompts are faster first tokens on voice
turns; compare `prompt=` in the turn log before/after.

**Defaults, reviewed.** `home_control`/`senses`/`media_tools` stay `false`
in code — flipping a live house is a deliberate `sc.toml` edit, not a
silent default change — and `sc.toml.example` now documents all three with
recommended `true` for Jack's house (presence, speak and heartbeat ride the
catalog; senses are near-free when quiet). Verify the live `/etc/sc/sc.toml`
values before assuming: the 16 Dec screenshots show house/media working, so
at least some are already on.

**Setup (Jack, once).** HA side is catalog data only
(`deploy/home-assistant/` Phase 6): publish the presence map (+ occupancy
if sensors exist), replace the notice automation, list the household in
`task_household`. Then `home_control = true`, `senses = true` in
`/etc/sc/sc.toml` if not already, and restart sc-core.

**Verify live:** which `person.*` entities exist and which one drives "Jack
is home"; state values and flap rate over a day; whether any occupancy
sensors exist and their entity ids/rooms; catalog payload carries `ts`,
`presence` with `since`, `occupancy` if published, republishing at least
every minute. Acceptance: "who's home?" correct home/away/unknown; announce
routes to the occupied room; quiet-turn prompt log shows senses near-zero;
a camera detection appears in context within one turn, in full once, then
compact; publisher stopped 10 minutes → presence worded last-known,
heartbeat neither acts nor routes on it.

## 28. Self-model loop: act, record, learn (`actions_retention_days`)

Her actions are part of her continuity now. Every path that does something —
or refuses to — writes one row to the `actions` table in the same SQLite
database (`sc/workspace.py`, plumbing in `sc/selfmodel.py`), so "what have
you done today?", "why did you do that?" and "what are you working on?" are
answered from the record, never from the model's memory of itself. No HA
changes, no new scripts, topics or services; the table is additive
(`CREATE TABLE IF NOT EXISTS`), so an older build opens the same database
and ignores it. Back up the DB before deploying anyway, as with sections
24–27.

**Who writes what.** One execution, one row; failures and refusals are rows
too. `actor` says which path acted:

| actor | path |
|---|---|
| `rule` | rules-parser command turns in `sc/brain.py`: house and media commands incl. misses ("nothing was changed"), download confirm resolutions and cancellations, explicit follow-up promises, parser/task failures |
| `decide` / `heartbeat` | `sc/agency.py` (section 26, unchanged) |
| `tool` | typed tool executions (`sc/tools.py:run_tool`), read-only tools included, timeouts and crashes included |
| `task` | registry task outcomes (`sc/tasks.py`): speak, request_media, scenes, shopping, bins, Tapline — refusal, confirmation asked, pending yes/no/expired, executor result. A task run through a tool or a rules turn is logged here once, not again by the caller |
| `job` | background job outcomes (`sc/jobs.py`): research/skill/summary done, failed, put back, unknown kind |
| `watcher` | a download watch reaching its terminal state (`sc/requests.py`), exactly once because the notice claim is the gate |
| `clock` | a timer ringing (the one extension past the plan's list; a ring is something she did) |

Test/unknown-origin turns write nothing (section 26's sealing, applied to
the log too). Rows are kept `actions_retention_days` (default 90), pruned on
insert. **Privacy:** the owner sees every action; anyone else only actions
that were for them — in the why/what answers, the open-loops answer and the
prompt block alike. There is no off switch: recording is part of acting.

**Open loops.** `open_loops_store` holds promises: a download to announce
(written when the watch is created, closed when its terminal notice is
claimed), research to report back (the `later` tool; closed when the job
finishes), and explicit untimed promises — "remind me about the plumber
quote", "follow up on the quote" — due tomorrow. Timed reminders stay with
the timer tool, which actually rings; questions promise nothing. Pending
confirmations and live timers/downloads/research join them in
`WorkStore.open_loops()`, which now feeds both the heartbeat prompt
(confirmations and promises due within a day included) and the rules answer
to "what are you working on?" — running download with progress, timers due,
pending confirmations, promises, queued research, privacy-scoped per
person. Nothing open is said plainly, not padded.

**Earlier today.** Owner-alone turns carry a compact "Earlier today you did
these things" block (latest five consequential actions; read-only lookups
and housekeeping jobs are recorded but not shown). Anyone else in the talk
means no block at all, and it is the first block trimmed under prompt
pressure (`sc/context.py`), so it costs a voice turn nothing when the
prompt is tight.

**Learning from outcomes.** Nightly reflection sees a compact summary of
the day's recorded actions alongside the conversation (counts by actor,
failures first, bounded lines); the guard does not move — at most
`mind_self_max_changed` (3) self-note lines a night, whatever the actions
say. Lesson extraction sees the recorded action a correction is about
(matched in code, cited as `(action #id)` on the lesson's applies line), so
"pause, don't turn off" after a heartbeat turn-off becomes a lesson grounded
in that record. A weak match cites nothing rather than the wrong action.

**Setup (Jack, once).** None required. Optional: `actions_retention_days`
in `/etc/sc/sc.toml` if 90 days of action history is too much or too little.

**Verify live:** ask "what have you done today?" after a house command, a
speak announcement and a refused guest task — all three should be there,
worded from the record; ask Amy the same and she should see only her own;
start a download and ask "what are you working on?" mid-download (progress
shown), then again after the ready announcement (loop closed); say "remind
me about the bins" and check it appears in the heartbeat's open loops and
the working-on answer, and that "remind me about the bins at 6pm" still
sets a ringing timer instead; correct a heartbeat action and check the next
morning's lesson cites the action id; watch a tight voice prompt trim the
earlier-today block first (`prompt trimmed` in the turn log).

## 29. Dashboard surfacing: one Cortana state (`sc-apps`, Phase 8)

The house can see what she is doing. sc-apps now publishes ONE truthful
Cortana sensor, `sensor.cortana_status` (ready / degraded / down),
retained on MQTT `sc/state/cortana`, beside the per-app sensors. It
lives in sc-apps, not sc-core, on purpose: sc-apps is independent of the
brain, so it can still say "down" when sc-core cannot speak for itself.
Derivation is one function (`sc/apps.py:derive_cortana`) over the app
probes, sc-core's `/healthz` (model + memory health, active turn) and a
read-only look at her task tables (download watches, open loops,
pending confirmations, next timer) — so no dashboard probe can
contradict another, and the Orin view's brain/model tiles and
"16 of 17 up" roll-up stop being Cortana's state. Rules: not running
and not answering health is **down**; running but not answering, model
not answering, memory problem, or task tables unreadable is
**degraded** with a plain reason; health answering ok is **ready** even
if a unit probe disagrees (started by hand, model served elsewhere) —
health is the stronger evidence she works. A failed download is a task
outcome she already notices about, never "degraded". Attributes carry
`current_task` (active turn first, then downloading title + progress,
then waiting confirmation / open loops), `open_loops`, `downloading`,
`recently_added` (ready, last 7 days), `ready_recent` (last day),
`model` (named once) and `updated`. All published wording is plain
household language: app `detail`/`state` attributes are now Running /
Not answering / Stopped / Off on purpose, with no HTTP codes anywhere
in either payload.

**Setup (Jack, once).** Deploy the updated `sc/apps.py` and restart
sc-apps. Defaults read health at `http://127.0.0.1:8770/healthz` and
task tables at `/var/lib/sc/sc.db`; set `SC_CORTANA_HEALTH_URL` /
`SC_DB_PATH` in the sc-apps unit environment if `sc.toml` moved them.
sc-apps needs read access to the database file (check the unit's user).
No new MQTT bridge topic: `sc/state/#` and `homeassistant/+/sc_orin/#`
already cross. HA side — template sensors, Home attention strip
(fire ban, download ready, phone low), Movies downloading/recently
added, System Cortana card, Tapline last-tap card, Ask Cortana rename,
labelled nav, collapsed empty rooms — is paste-ready YAML in
`deploy/home-assistant/dashboard/`, for the KEEP generator **inputs**
(KEEP and its dashboards live outside this repo; never paste into
generated build output).

**Verify live:** `sensor.cortana_status` appears and matches "what are
you working on?"; stop sc-core and it says down within one poll
(~30 s), stop only the model and it says degraded in plain words; a
voice-requested film appears in Movies as downloading, then recently
added, and on Home's attention strip for a day; the fire and
phone-battery placeholder entities in `template-sensors.yaml` point at
the real Today-banner and phone entities; `sensor.tapline_last_tap`
exists with the result attribute the card reads; the KEEP generator
inputs location is confirmed and HA serves regenerated output; no
household screen says KEEP, ATHENA or Orin, or shows an HTTP code.


## 30. Multi-model swapping: vision and decision roles (Phase 9)

One model is resident (chat, Qwen3 4B). A task whose registry record
declares `model_role = "vision"` or `"decision"` borrows the Orin:
`sc/modelswap.py` queues the request, never swaps while a turn is
generating (a task borrow is the designed exception — generation is
paused on its result, so chat pauses ~15–30 s while the vision model
loads), swaps through the existing model-picker API (`sc-model use`,
test answer and rollback reused), runs the task, and swaps back to chat
after `model_swap_idle_s` (default 120) with an empty queue. A failed
swap leaves chat resident and the task refuses honestly.

**Vision.** `look_at_camera` (household tier): allowlisted camera →
`script.keep_cortana_snapshot` in HA saves a JPEG to the shared snapshot
dir → swap to Qwen3-VL-2B (mmproj vision encoder) → one bounded
description → actions-log memory + spoken answer if a room was named →
swap back on idle. `vision_cameras` ships **empty**: she can look at no
camera until Jack lists one (`"front door:camera.front_door"`, optional
extra `:trigger_entity` fields), and the HA script carries the same
allowlist as a second gate. Selective inference: the optional
`automation.cortana_vision_trigger.yaml` (ships disabled) lets cheap
motion/person entities gate when she looks at all.

**Models.** `models.conf` gains an optional `mmproj=FILE` token after
CTX; a vision model whose encoder file is missing is not offered.
`deploy/v3/fetch-vision-model.sh` downloads Qwen3-VL-2B Q4_K_M + Q8_0
mmproj (~1.6 GB, size + sha256 verified, NVMe space checked) — Jack
runs it off-peak; it first checks the pinned llama.cpp container is
b6887+ and stops with a clear message otherwise (SmolVLM2 fallback is
documented in the script header). Nothing downloads automatically.

**Decision triage** is an experiment behind `decision_triage = false`.
Rules stay the heartbeat triage. `tools/decision_bench.py` scores rules
vs the small decision model (Qwen3 0.6B candidate) on labelled events;
flip the flag only if it wins on accuracy without more false alarms.
The score threshold (0.85) is enforced in code, not trusted to the model.

**Status.** `sensor.cortana_status` gains `model_role`, `model_status`
("Cortana is looking…" while vision is resident) and `last_model_swap`;
the System card shows them. Kokoro TTS is out of scope (future).

**Setup (Jack, once).** Merge/deploy in stack order; run
`fetch-vision-model.sh --check-only`, then off-peak for real; add the
`qwen3-vl-2b` line to `/etc/sc/models.conf`; install the snapshot script
in HA with `allowed_cameras` mirroring `vision_cameras`; set
`vision_cameras` + shared `vision_snapshot_dir`; restart sc-core,
sc-model-picker, sc-apps.

**Verify live:** pinned llama.cpp build ≥ b6887; `/opt/sc/models` is on
the NVMe with headroom; snapshot dir is writable by HA and readable by
the Orin (and in HA's `allowlist_external_dirs`); "what's at the front
door?" swaps, answers, speaks, and chat is back within ~2 min; a
non-allowlisted camera is refused; dashboard shows "Cortana is
looking…" during the borrow; decision bench run before any flag flip.
