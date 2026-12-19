# Home Assistant side of Cortana (Phases 1, 3, 4, 6 and 8)

Paste-ready YAML for "speak through any speaker" (Phase 1), the generic
task registry's first new tasks (Phase 3: shopping-list add, bins reminder,
Tapline routine), heartbeat initiative (Phase 4: presence and fact sensors
in the catalog, notice routing), and senses/presence in every turn (Phase 6:
the full presence/occupancy catalog contract). The Orin side is
`sc/speak.py` / `sc/tasks.py` / `sc/agency.py` / `sc/home.py` / `sc/senses.py`
(runbook `deploy/v3/README.md` sections 23, 25, 26 and 27); this
folder is the Home Assistant side Jack pastes and approves. Household UI naming: **Ask Cortana** everywhere
(Phase 8, `dashboard/` in this folder: the "Ask KEEP" label is retired
there, along with the attention strip and the one Cortana state card).

## Install order

1. **Check the entities (verify live).** In Developer Tools > States, confirm:
   - the six speakers exist: `media_player.bathroom`, `media_player.downstairs`
     (bedroom), `media_player.upstairs`, `media_player.jack_s_2nd_echo_pop`
     (echo pop / my room), `media_player.home_theater`,
     `media_player.lounge_party_time` (lounge / everywhere / party);
   - the Alexa Media Player notify entity for each Echo/group
     (`notify.alexa_media_*`) — edit `notify_by_target` in the script if they differ;
   - the Piper TTS entity (`tts.piper` in the script) and its voice. To sound like
     one person, set HA Piper to her local voice (en_GB-alba-medium) if available;
     the Assist pipeline's en_GB cori is a different voice.
2. **Add the script.** `script.keep_cortana_speak.yaml` → Settings > Automations &
   scenes > Scripts > Add script > Edit in YAML. It must end up as
   `script.keep_cortana_speak`, or sc-core will (honestly) say speaking isn't set up.
3. **Wire KEEP.** Merge the fragments in `keep-integration-snippets.yaml` into the
   catalog publisher (script + speakers published; presence optional until Phase 6)
   and the "run her commands" automation (speak branch; answer ok when queued).
4. **Bridge the notice topic.** Add `topic sc/cortana/notice out 1` to the Orin
   mosquitto bridge (`/etc/mosquitto/conf.d/ha-bridge.conf`, runbook section 15)
   and restart mosquitto on the Orin. Without this, notices never reach HA.
5. **Replace the notice automation** with `automation.cortana_notice.yaml`
   (persistent notification always; spoken in its room only when sc-core set
   `speak: true`, with time/presence re-checked here).
6. **Turn it on in sc-core.** `/etc/sc/sc.toml`: `home_control = true` and
   `speak = true` (the default), then restart sc-core. See
   `deploy/v3/sc.toml.example` for the speak settings (default room lounge,
   proactive 08:00–22:00 max 4/day, volume caps, per-speaker `speak_via`).

## Speaker allowlist

The script refuses any target outside the six speakers above, whatever sc-core
sent. That list, `sc/media.py` SPEAKERS and `sc/speak.py` ROOM_BY_ENTITY must stay
in step; adding a speaker means editing all three (and the runbook table).

Echo rooms hear **Alexa's voice** (`speak_via = alexa`): Echoes cannot play
arbitrary audio, so her Piper voice cannot reach them. A player that supports
arbitrary audio (Sonos, Cast, Kodi) can be set per room in sc.toml, e.g.
`speak_via = ["lounge:tts"]`, and hears Piper through `tts.speak`, or
`"lounge:announce"` for a TTS media source with `announce: true` ducking.

## Verify live (the Phase 1 spike — record results in runbook section 23)

Per speaker, before trusting it:

- [ ] Alexa announce works and ducks/resumes music playing in that room.
- [ ] `media_player.lounge_party_time` (a group) announces to all members, or
      note how it misbehaves and point the lounge at a single Echo instead.
- [ ] Announce volume is sane at night (the script does not set Echo volume).
- [ ] Unplug/pause one speaker: Cortana says it didn't answer, not that she spoke.
- [ ] For any room set to `tts`/`announce`: Piper plays, ducks/resumes, and the
      volume cap lands where expected.
- [ ] At 23:00 a proactive (heartbeat) notice notifies but does not speak;
      a dictated "tell the lounge …" still speaks.
- [ ] From voice and from Assist: announce to two different rooms.

## Adding a task (Phase 3 pattern — documented once)

Every task Cortana can do is one record in `sc/tasks.py` (name, description,
arg schema, tier auto|confirm|never, who owner|household|anyone, executor,
monitor, completion notice, room default). The rules parsers, the model
router's tool enum, her capabilities line and the tier/who checks all read
that record, so a new capability is data plus — usually — one KEEP script
here, not new parser code paths. The pattern, end to end:

1. **Registry entry** in `sc/tasks.py` `TASKS` (executor `keep_script` with
   the script id below), plus a small rules front-end parser if people will
   ask for it by voice, and tests in `tests/sc/test_tasks.py`.
2. **KEEP script** in HA, `script.keep_<task>`, fields = the task's args.
   The script is the second allowlist gate: it re-checks its inputs (one
   list, an allowlist of routine names, the speaker list) and can only do
   the one thing, whatever sc-core sent. Copy `script.keep_shopping_add.yaml`
   as the template.
3. **Catalog**: the script must appear in KEEP's catalog (the publisher
   already publishes `script.keep_*` — check it isn't excluded by name).
   Until it does, sc-core does not offer the task to the model, does not
   claim it in her capabilities, and refuses honestly when asked.
4. **Command branch**: one branch in KEEP's "run her commands" automation
   matching the script id, calling it with the payload's data fields, then
   publishing the ok/not-ok result on `sc/home/result` — see
   `keep-task-snippets.yaml`. No new MQTT topics.
5. **Not a scene**: add the script id to `NOT_SCENES` in `sc/home.py`, or
   scene matching / the decide tools could run it by name with no fields.
6. **Config**: nothing needed to enable it (registered = on). Switch it off
   with `tasks_disabled = ["<task>"]` in `sc.toml`; household tasks need
   people listed in `task_household`. See runbook section 25.

A task that only needs HA *data* (bins reminder) skips the script: publish an
entity in the catalog whose state is the fact, and a python executor in
`sc/tasks.py` composes the action (speaking it, via the Phase 1 script). No
entity = she says it isn't published yet; she never invents the fact.

## Phase 3 install (shopping, bins, Tapline)

1. Add `script.keep_shopping_add.yaml` and `script.keep_tapline_routine.yaml`
   as scripts (must end up with exactly those entity ids). Edit the
   VERIFY LIVE variables: the todo list entity, the Tapline routine
   allowlist and conversation sentence/agent.
2. Merge `keep-task-snippets.yaml`: catalog (both scripts published; a bins
   entity whose state reads as the reminder, e.g. `sensor.keep_bins`) and
   the two command-automation branches.
3. In `/etc/sc/sc.toml`, list the household: `task_household = ["amy", ...]`
   (Jack is the owner by default). Restart sc-core.
4. Verify live: "add milk to the shopping list" lands on the list and she
   says so; an unlisted routine is refused by the script and she says it
   wasn't run; "remind the house about the bins" speaks HA's bins state in
   the lounge, and with the bins entity removed from the catalog she says
   she doesn't know; a guest (not in `task_household`) asking for any of
   the three is refused; `tasks_disabled = ["tapline_routine"]` + restart
   and she honestly says she can't run Tapline routines.

## Phase 4 install (heartbeat initiative: presence, fact sensors, notice routing)

Orin side is `sc/agency.py` (runbook section 26). HA side is catalog data only —
no new scripts, no new MQTT topics, and trusted heartbeat actions ride the
existing `sc/home/cmd` re-check as ordinary catalog commands.

1. **Presence in the catalog.** Merge the Phase 4 fragment in
   `keep-integration-snippets.yaml` section 1: publish `person.jack` (the same
   entity behind the dashboard's "Jack is home" chip — verify live) as a
   top-level `presence` map or a catalog item. This gates proactive heartbeat
   speech: nobody home means a notification, not speech to an empty house.
   Without it presence is unknown and speech is gated by hours/cap only.
2. **Fact sensors.** Publish bins and fire danger as catalog items whose state
   reads as the fact (`sensor.keep_bins`, `sensor.keep_fire`; see the snippet).
   The Today view already shows both, so something in HA knows them — verify
   live which entities, and publish those states. No entity = the heartbeat
   stays silent about bins/fire; she never invents either.
3. **Notice routing.** Confirm `automation.cortana_notice.yaml` is the live
   notice automation. Heartbeat notices carry `kind`/`owner`/`priority`/`room`;
   `heartbeat_action` notices always have `speak: false` (trusted actions are
   quiet) and must not be spoken in HA.
4. **Trusted actions are opt-in on the Orin, not here.** `heartbeat_actions`
   ships empty. Enabling the recommended list is a `sc.toml` edit after
   checking entity ids against the live catalog (runbook section 26) — nothing
   in HA changes when it is enabled, because KEEP's command re-check already
   covers `media_player.media_pause` and `light.turn_off`.
5. Verify live: set `person.jack` away (or leave) and confirm a heartbeat
   notice notifies but does not speak; come home and confirm the next one can
   speak in the lounge inside 08:00–22:00; check the catalog payload on
   `sc/home/catalog` carries `presence` and the bins/fire states, and that it
   republishes at least every minute (the heartbeat refuses to act on a
   catalog older than 5 minutes by default).

## Phase 6 install (presence and occupancy in the catalog)

Orin side is `sc/home.py` / `sc/senses.py` / `sc/brain.py` / `sc/agency.py`
(runbook section 27). HA side is catalog data only — no new scripts, no new
MQTT topics, no new command branches. Phase 4's minimal `person.jack`
presence already works; this phase widens it to the full contract and adds
occupancy routing.

1. **Verify live what presence exists.** In Developer Tools > States, list
   `person.*`: confirm `person.jack` (and any household members) and that
   the entity behind the dashboard's "Jack is home" chip is the same one
   Cortana will read. Check the state values (`home` / `not_home` / a zone
   name) and how much it flaps over a day — debounce in HA (tracker
   settings or a delayed template helper) if it toggles while Jack is home.
2. **Publish the full presence map.** Merge the Phase 6 fragment in
   `keep-integration-snippets.yaml` section 1 into the catalog publisher:
   `presence` with `state`/`entity`/`since` per household member, and the
   catalog `ts` field if it isn't there yet (freshness wording and the
   heartbeat's stale-catalog refusal depend on it). Household members only —
   presence is household data, and guests' person entities don't belong in
   the catalog.
3. **Occupancy only if sensors exist.** Check for `binary_sensor.*occupancy*`
   (or mmWave presence sensors). If they exist, publish the `occupancy` map
   keyed by canonical speak rooms (lounge, bedroom, bathroom, upstairs,
   echo pop, home theatre), or publish the sensors as catalog items with
   `device_class: occupancy` and a room `area`. If they don't exist, publish
   nothing: routing falls back to the default room and nothing else changes.
   Don't buy hardware for this phase.
4. **Notice automation.** Replace with the current
   `automation.cortana_notice.yaml`: its presence second gate is now
   household-wide (anyone home passes), so a notice routed to an occupied
   room isn't blocked because Jack specifically is out. Heartbeat notices
   also carry `presence` (home/away/unknown, never names) and `room_reason`
   for debugging; the automation doesn't need them.
5. **Orin side.** `home_control = true` (presence rides the catalog) and
   `senses = true` for camera/radio; list the household in
   `task_household = [...]` so they can see presence in conversation
   (guests can't). Defaults stay off in code — turning them on is a
   deliberate `sc.toml` edit; see `sc.toml.example` for the recommended
   values and the presence debounce/stale knobs. Restart sc-core.
6. Verify live: ask "who's home?" with Jack home, away, and with the
   presence fragment removed (honest unknown, not nobody); check the
   catalog payload on `sc/home/catalog` carries `ts`, `presence` with
   `since`, and `occupancy` if published; with occupancy in one room only,
   a heartbeat notice speaks there (`room_reason` says why); stop the
   catalog publisher for 10 minutes and confirm she words presence as
   last-known and the heartbeat won't act or route on it; ask "what does
   the camera see?" for full senses detail, and check an ordinary turn's
   prompt carries one quiet senses line (sc-core log prompt tokens).

## Phase 8 install (dashboard surfacing: one Cortana state, Ask Cortana)

Orin side is `sc/apps.py` (runbook section 29); the YAML lives in
`dashboard/` in this folder. KEEP's dashboards and generator stay
outside this repo — every fragment goes into the generator **inputs**,
then regenerate; never paste into generated build output.

1. Deploy the updated `sc/apps.py`, restart sc-apps, and confirm
   `sensor.cortana_status` (ready/degraded/down + current task, open
   loops, downloading titles) appears in HA. No new MQTT bridge topic:
   `sc/state/#` already carries it (verify live). sc-apps needs read
   access to `/var/lib/sc/sc.db`; `SC_CORTANA_HEALTH_URL` / `SC_DB_PATH`
   override the defaults if `sc.toml` moved them.
2. Install `dashboard/template-sensors.yaml` as an HA package after
   pointing its fire and phone-battery placeholders at the real
   entities (the ones behind the Today fire banner and Jack's phone).
3. Put `dashboard/home-cards.yaml` (Ask Cortana button replacing
   "Ask KEEP", attention strip, Tapline last-tap card),
   `dashboard/movies-cards.yaml` (Downloading / Recently added) and
   `dashboard/system-cards.yaml` (the one Cortana state card, replacing
   the brain/model probe tiles and HTTP-code text) into the KEEP
   generator inputs for Home / Movies / System; apply the labelled
   nav, collapsed empty rooms and rename guidance in
   `dashboard/keep-generator-inputs.yaml`. Regenerate.
4. Tapline is card-only: verify live `sensor.tapline_last_tap` and its
   result attribute; no Tapline changes.
5. Verify live per `dashboard/README.md`: stop sc-core and the sensor
   says down in plain words; a voice-requested film shows as
   downloading then recently added; fire-ban and phone-low appear on
   Home's attention strip; no household screen says KEEP or shows an
   HTTP code.

## Phase 9 install (multi-model swapping: vision)

1. Add `script.keep_cortana_snapshot.yaml` as `script.keep_cortana_snapshot`.
   Set `allowed_cameras` to exactly the cameras Jack listed in
   `vision_cameras` (sc.toml) — both allowlists must agree; empty means she
   can look at nothing, which is how it ships.
2. `snapshot_dir` in the script must be writable by HA, readable by the
   Orin (shared mount), match `vision_snapshot_dir` in sc.toml, and be in
   HA's `allowlist_external_dirs`. Verify live before relying on it.
3. Optional selective inference: `automation.cortana_vision_trigger.yaml`
   ships disabled. Fill in one person/motion trigger + camera per copy,
   then enable. Cheap detection gates the vision model; she never watches
   continuously.
4. Verify live: ask "what's at the front door?" — snapshot taken, dashboard
   shows "Cortana is looking…", answer spoken, chat model back within the
   idle timeout. A camera not on both allowlists is refused.
