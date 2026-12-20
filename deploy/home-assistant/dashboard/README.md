# Dashboard surfacing (Phase 8)

The house can see what Cortana is doing, and household UI says her name
once: **Ask Cortana** everywhere. KEEP / ATHENA / Orin are operator
names, System view only.

KEEP's dashboards and their generator live **outside this repo**. This
folder is paste-ready YAML for the generator **inputs** (and for any
hand-built view): edit the inputs, regenerate, never paste into
generated build output — hand edits there are silently dropped on the
next regeneration.

## What feeds what

One sensor is the whole Cortana truth on every view:
`sensor.cortana_status` (ready / degraded / down), published retained by
sc-apps (`sc/apps.py`) on MQTT `sc/state/cortana`. sc-apps derives it in
one place from the app probes, sc-core's `/healthz` (model + memory
health, active turn) and a read-only look at her task tables (download
watches, open loops, pending confirmations). It lives in sc-apps, not
sc-core, so it can still say "down" when the brain cannot speak for
itself. Attributes: `label`, `reason` (plain words, no HTTP codes),
`current_task`, `open_loops`, `downloading` (titles + progress),
`recently_added` (ready in the last 7 days), `ready_recent` (last day,
feeds the attention strip), `model`, `updated`.

The old contradictory probes (brain tile, model tile, "16 of 17 up"
roll-up as Cortana's state) are replaced by this sensor. The app grid
stays as inventory for opening apps; its detail text is plain now
(Running / Not answering / Stopped / Off on purpose).

## Install

1. **Orin side.** Deploy the updated `sc/apps.py` and restart sc-apps.
   Defaults: health at `http://127.0.0.1:8770/healthz`, task tables at
   `/var/lib/sc/sc.db`; override with `SC_CORTANA_HEALTH_URL` /
   `SC_DB_PATH` in the sc-apps unit environment if `sc.toml` moved them.
   sc-apps needs read access to the database file (verify live which
   user the unit runs as). The MQTT bridge already carries `sc/state/#`
   and `homeassistant/+/sc_orin/#`, so no new bridge topic — verify
   live that `sensor.cortana_status` appears in HA.
2. **Template sensors.** Install `template-sensors.yaml` as an HA
   package (or merge its `template:` block), after editing the three
   verify-live placeholder entities (fire ban / fire danger, phone
   battery). Reload template entities.
3. **Cards into the generator inputs.** `home-cards.yaml` (Ask Cortana
   button, attention strip, Tapline last tap) → Home input;
   `movies-cards.yaml` (Downloading, Recently added) → Movies input;
   `system-cards.yaml` (Cortana state, apps summary) → System/Orin
   input, removing the old brain/model tiles and HTTP-code text.
   `keep-generator-inputs.yaml` carries the labelled-nav, collapsed
   empty-rooms and Ask Cortana rename guidance for the inputs.
   Regenerate and check the output; do not hand-edit the output.
4. **Tapline card only.** The last-tap card reads the assumed
   `sensor.tapline_last_tap`; no Tapline changes. Verify live the
   sensor and its result attribute name, then trim the card's fallback
   chain to match.

## Verify live

- [ ] `sensor.cortana_status` exists, says `ready`, and its
      `current_task` / `downloading` attributes match what she says
      when asked "what are you working on?".
- [ ] Stop sc-core: within one poll (~30 s) the sensor says `down`
      with a plain reason; start it: `ready` again. Stop only the
      model: `degraded`, "her model is not answering".
- [ ] Request a film by voice: it appears under Movies → Downloading
      with progress, then under Recently added, and on Home's
      attention strip for a day after it is ready.
- [ ] Fire entities: the placeholders point at the real Today-view
      fire banner entities; on a High+ / total-fire-ban day the strip
      shows it on Home.
- [ ] Phone battery entity is Jack's phone; under 20% the strip shows
      it, and the strip disappears entirely when nothing needs
      attention.
- [ ] `sensor.tapline_last_tap` exists; tap a sticker and the Home
      card shows the tap and its result.
- [ ] No household screen says KEEP, ATHENA or Orin, or shows an HTTP
      code; nav is labelled Home / Today / Movies / System; empty
      rooms are one collapsed line, not four cards.
- [ ] KEEP generator inputs location confirmed, and the regenerated
      output (not a hand edit) is what HA is serving.
