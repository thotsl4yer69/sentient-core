# Home Assistant side of Cortana speaking (Phase 1)

Paste-ready YAML for "speak through any speaker". The Orin side is `sc/speak.py`
(runbook `deploy/v3/README.md` section 23); this folder is the Home Assistant side
Jack pastes and approves. Household UI naming: **Ask Cortana** everywhere (the
"Ask KEEP" label on the Home view is a dashboard change, Phase 8).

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
