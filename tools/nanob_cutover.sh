#!/usr/bin/env bash
# Hard cutover on nano-desktop: ATHENA and ORACLE out, Sentient Core v3 in.
#
#   sudo bash tools/nanob_cutover.sh go         everything below in one run: stop (asks first), then
#                                               opt, install, start and the B1 text test in the
#                                               background, then enable v3 at boot
#   sudo bash tools/nanob_cutover.sh verify     after the reboot: old stack down, v3 and kept apps up
#   sudo bash tools/nanob_cutover.sh status     read-only: old stack, kept apps, ports, RAM
#   sudo bash tools/nanob_cutover.sh stop       stop, disable and block the old stack (asks first)
#   sudo bash tools/nanob_cutover.sh rollback   put the old stack back exactly as "stop" found it
#   sudo bash tools/nanob_cutover.sh opt        bind-mount /opt/sc onto the NVMe for the v3 install
#
# Nothing here deletes anything. "stop" moves the old unit files and drop-ins into its
# state folder, masks the units, comments out the old stack's cron lines (asking about
# each one) and copies ATHENA's memory databases aside. "rollback" reverses all of it.
# Deleting the old files is a separate, later step: after v3 passes its text test and
# the Orin reboots clean.
set -uo pipefail
export LC_ALL=C

EXPECT_HOST=nano-desktop
EXPECT_ED25519=SHA256:rEYwxWX82BjQHaG1XtLrPa4DzojLq6tQgj1KSVFvVsA   # fleet FLEET_STATE_2026-12-11
STATE_ROOT=${STATE_ROOT:-/mnt/orin-ai/cutover}
SYSTEMD_ETC=${SYSTEMD_ETC:-/etc/systemd/system}
FSTAB=${FSTAB:-/etc/fstab}
PROC=${PROC:-/proc}                  # overridable for tests only
TTY=${CUTOVER_TTY:-/dev/tty}         # answers come from the terminal, even when output is piped
CRON_USERS=(nano root)

# The old stack, in stop order: the watchdog first so it cannot restart anything.
OLD_UNITS=(orin-watchdog.timer orin-watchdog.service orin-kiosk.service orin-dashboard.service
           orin-voice.service orin-oracle.service orin-core.service orin-llm.service
           coretana-console.service ollama.service voice-companion.service)
# Kept. Each one that was running before "stop" must still be running after it.
# gods-eye and tempest were paused on 2026-12-15 (Jack: they can run on the ATHENA PC).
KEEP_UNITS=(iptv-fileserver.service mosquitto.service
            redis-server.service docker.service)
# orin-* units that are deliberately not part of the cutover (none left).
KEEP_ORIN=()
# Kept through the cutover, retired after it on purpose: verify accepts them gone.
# orin-ha-cert-renew only renewed the TLS cert of orin-dashboard (ATHENA's dashboard).
RETIRED_KEEP=(orin-ha-cert-renew.timer orin-ha-cert-renew.service)
# After the clean-up: KEEP in Home Assistant is the one dashboard, so v3's own feed app stays off,
# and v3's state is backed up every night.
ONE_DASHBOARD_OFF=(sc-feed.service)
BACKUP_TIMER=sc-backup.timer
BACKUP_DIR=${SC_BACKUP_DIR:-/mnt/orin-ai/backups/sc-v3}
ATHENA_DBS=(/mnt/orin-ai/data/memory.db /mnt/orin-ai/data/explicit-memory-v1.sqlite3)
CRON_OLD_RE='orin-(core|llm|oracle|voice|dashboard|kiosk|watchdog)|athena|oracle|kiosk|coretana|sentient|ollama|airi'
CRON_KEEP_RE='iptv|m3u|playlist'
OPT_SRC=/mnt/orin-ai/sc-opt
OPT_LINE="$OPT_SRC /opt/sc none bind,nofail,x-systemd.requires-mounts-for=/mnt/orin-ai 0 0"
REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
SC_USERS=jack
V3_UNITS=(sc.target sc-llm.service sc-core.service sc-stt.service sc-voice.service)
# Installed later (install.sh --avatar / --model-picker): checked when present.
V3_OPTIONAL=(sc-avatar.service sc-model-picker.service sc-oracle.service sc-agent.service sc-wyoming.service sc-net.service sc-apps.service)
GO=0
RESULT_FILE=""

say()  { printf '\n== %s\n' "$*"; }
ok()   { printf ' OK  %s\n' "$*"; }
warn() { printf ' !!  %s\n' "$*"; }
die()  { printf 'STOP %s\n' "$*"; [[ -n "$RESULT_FILE" ]] && printf 'FAIL %s\n' "$*" > "$RESULT_FILE"; exit 1; }
ask()  { printf '%s ' "$1"; ANSWER=""; read -r ANSWER <&9 || true; printf '  -> %s\n' "${ANSWER:-<enter>}"; }
in_list() { local x=$1; shift; local y; for y in "$@"; do [[ "$x" == "$y" ]] && return 0; done; return 1; }
exists() { local s; s=$(systemctl show "$1" -p LoadState --value 2>/dev/null); [[ -n "$s" && "$s" != not-found ]]; }
mem_avail() { awk '/MemAvailable/{print int($2/1024)}' /proc/meminfo; }

guard() {
  (( EUID == 0 )) || die "run with sudo"
  local host fp
  host=$(hostname)
  fp=$(ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub 2>/dev/null | awk '{print $2}')
  [[ "$host" == "$EXPECT_HOST" && "$fp" == "$EXPECT_ED25519" ]] \
    || die "this is not the recorded nano-desktop (host=$host ed25519=$fp). Nothing was changed."
}

# "port address unit" for every listening TCP socket; the unit comes from the
# owning process's cgroup (docker containers show as docker-<id>.scope).
listeners() {
  local laddr rest pid unit
  while read -r _ _ _ laddr _ rest; do
    pid=$(grep -o 'pid=[0-9]*' <<<"$rest" | head -1 | cut -d= -f2)
    unit=-
    if [[ -n "$pid" && -r $PROC/$pid/cgroup ]]; then
      unit=$(sed -n 's#.*/\([^/]*\.\(service\|scope\)\)$#\1#p' "$PROC/$pid/cgroup" | tail -1)
    fi
    printf '%s %s %s\n' "${laddr##*:}" "${laddr%:*}" "${unit:--}"
  done < <(ss -Htlnp 2>/dev/null) | sort -n -u
}
old_listeners() { listeners | awk 'NR==FNR{old[$1]; next} ($3 in old)' <(printf '%s\n' "${OLD_UNITS[@]}") -; }

status() {
  guard
  say "old stack (unit, active, enabled)"
  local u
  for u in "${OLD_UNITS[@]}"; do
    exists "$u" || continue
    printf '  %-28s %-10s %s\n' "$u" "$(systemctl is-active "$u")" "$(systemctl is-enabled "$u" 2>/dev/null)"
  done
  say "kept (unit, active, enabled)"
  for u in "${KEEP_UNITS[@]}"; do
    exists "$u" || continue
    printf '  %-28s %-10s %s\n' "$u" "$(systemctl is-active "$u")" "$(systemctl is-enabled "$u" 2>/dev/null)"
  done
  say "listening ports (port, address, unit)"
  listeners | sed 's/^/  /'
  say "docker containers running"
  docker ps --format '  {{.Names}} {{.Status}}' 2>/dev/null
  say "RAM available: $(mem_avail) MB"
  [[ -L "$STATE_ROOT/latest" ]] && say "last cutover state: $(readlink -f "$STATE_ROOT/latest")"
  return 0
}

stop_old() {
  guard
  local stamp dir u k o deps
  stamp=$(date +%Y%m%d-%H%M%S)
  dir="$STATE_ROOT/$stamp"
  mkdir -p "$dir/units" "$dir/athena-memory" || die "cannot create $dir"
  chmod 700 "$STATE_ROOT" "$dir"
  exec > >(tee -a "$dir/stop.log") 2>&1
  say "Cutover stop, $stamp (log: $dir/stop.log)"

  say "Checks (nothing changes until you confirm)"
  local unknown=()
  while read -r u _; do
    [[ -z "$u" ]] && continue
    in_list "$u" "${OLD_UNITS[@]}" || in_list "$u" "${KEEP_ORIN[@]}" || unknown+=("$u")
  done < <(systemctl list-unit-files --no-pager --no-legend 'orin-*' 2>/dev/null)
  (( ${#unknown[@]} == 0 )) || die "orin-* units on neither list: ${unknown[*]}. Tell Claude which side they belong on. Nothing was changed."
  ok "every orin-* unit is classified"

  for k in "${KEEP_UNITS[@]}"; do
    exists "$k" || continue
    deps=" $(systemctl show "$k" -p Requires -p Requisite -p BindsTo -p PartOf --value 2>/dev/null | tr '\n' ' ') "
    for o in "${OLD_UNITS[@]}"; do
      [[ "$deps" == *" $o "* ]] && die "$k depends on $o, so stopping $o would stop $k too. Nothing was changed."
    done
  done
  ok "no kept app depends on the old stack"

  local p8088
  p8088=$(listeners | awk '$1 == 8088 {print $3; exit}')
  if [[ -n "$p8088" ]] && in_list "$p8088" "${OLD_UNITS[@]}"; then
    die "port 8088 (the IPTV playlist) belongs to $p8088, which is being stopped. Nothing was changed."
  fi
  local m3u_before
  m3u_before=$(curl -s -m 5 -o /dev/null -w '%{http_code}' http://127.0.0.1:8088/iptv.m3u 2>/dev/null || true)
  ok "IPTV playlist: served by ${p8088:-nothing} (HTTP ${m3u_before:-none})"

  local present=()
  for u in "${OLD_UNITS[@]}"; do exists "$u" && present+=("$u"); done
  if (( ${#present[@]} == 0 )); then
    if systemctl is-active -q sc-core.service; then
      die "the old stack is already gone and v3 is running: the cutover is done. Check it with: sudo bash $0 verify"
    fi
    die "none of the old units exist; has the cutover already run? See: sudo bash $0 status"
  fi

  say "Will stop, disable and block"
  for u in "${present[@]}"; do
    printf '  %-28s %-10s %s\n' "$u" "$(systemctl is-active "$u")" "$(systemctl is-enabled "$u" 2>/dev/null)"
  done
  printf '  ports that go away with them:\n'
  old_listeners | sed 's/^/    /'
  local peers
  peers=$(old_listeners | awk '{print $1}' | while read -r port; do
            ss -Htn state established "sport = :$port" 2>/dev/null | awk -v p="$port" '{print "    :" p " <- " $4}'
          done | sort -u)
  if [[ -n "$peers" ]]; then
    printf '  connected to those ports right now (these clients lose them):\n%s\n' "$peers"
  else
    printf '  nothing is connected to those ports right now\n'
  fi

  say "Cron lines that mention the old stack (asked one by one)"
  declare -A cron_drop=()
  local user n line def
  for user in "${CRON_USERS[@]}"; do
    crontab -l -u "$user" >/dev/null 2>&1 || continue
    n=0
    while IFS= read -r line; do
      n=$((n + 1))
      [[ "$line" =~ ^[[:space:]]*(#|$) ]] && continue
      grep -qiE "$CRON_OLD_RE" <<<"$line" || continue
      if grep -qiE "$CRON_KEEP_RE" <<<"$line"; then def=n; else def=y; fi
      printf '  %s line %d: %s\n' "$user" "$n" "$line"
      if [[ $def == y ]]; then ask "    comment it out? [Y/n]"; [[ "${ANSWER,,}" == n* ]] || cron_drop[$user]+=" $n"
      else ask "    comment it out? (looks like IPTV) [y/N]"; [[ "${ANSWER,,}" == y* ]] && cron_drop[$user]+=" $n"; fi
    done < <(crontab -l -u "$user" 2>/dev/null)
  done
  [[ ${#cron_drop[@]} -eq 0 ]] && printf '  none chosen\n'

  printf '\n'
  ask "Type cutover to go ahead (anything else stops here, nothing changed):"
  [[ "$ANSWER" == cutover ]] || die "not confirmed. Nothing was changed."

  say "Recording the current state in $dir"
  systemctl list-units --type=service --state=running --no-legend --plain 2>/dev/null | awk '{print $1}' | sort > "$dir/running-before.txt"
  docker ps --format '{{.Names}}' 2>/dev/null | sort > "$dir/containers-before.txt"
  listeners > "$dir/listeners-before.txt"
  mem_avail > "$dir/mem-before.txt"
  : > "$dir/units.tsv"
  for u in "${present[@]}"; do
    printf '%s\t%s\t%s\n' "$u" "$(systemctl is-enabled "$u" 2>/dev/null)" "$(systemctl is-active "$u")" >> "$dir/units.tsv"
  done
  for k in "${KEEP_UNITS[@]}"; do
    exists "$k" && printf '%s\t%s\n' "$k" "$(systemctl is-active "$k")" >> "$dir/keep-before.tsv"
  done
  for user in "${CRON_USERS[@]}"; do
    if crontab -l -u "$user" > "$dir/cron.$user.before" 2>/dev/null; then :; else rm -f "$dir/cron.$user.before"; fi
  done
  ok "state recorded"

  say "Stopping the old stack"
  for u in "${present[@]}"; do
    systemctl stop "$u" 2>&1 | sed 's/^/  /'
    systemctl disable "$u" 2>&1 | grep -v -e 'Removed' -e 'no installation config' -e '^$' | sed 's/^/  /'
    printf '  stopped and disabled %s\n' "$u"
  done
  for u in "${present[@]}"; do
    local f="$SYSTEMD_ETC/$u"
    if [[ -L "$f" && "$(readlink "$f")" == /dev/null ]]; then :
    elif [[ -e "$f" || -L "$f" ]]; then mv "$f" "$dir/units/" && printf '  moved %s\n' "$f"; fi
    if [[ -d "$f.d" ]]; then mv "$f.d" "$dir/units/" && printf '  moved %s.d\n' "$f"; fi
  done
  systemctl daemon-reload
  for u in "${present[@]}"; do
    systemctl mask "$u" >/dev/null 2>&1 && printf '  masked %s\n' "$u" || warn "could not mask $u"
  done
  systemctl reset-failed >/dev/null 2>&1 || true

  for user in "${!cron_drop[@]}"; do
    awk -v drop="${cron_drop[$user]} " -v tag="#cutover-$stamp# " \
      'BEGIN{n=split(drop, a, " "); for(i=1;i<=n;i++) d[a[i]]=1} {print ((NR in d) ? tag $0 : $0)}' \
      "$dir/cron.$user.before" > "$dir/cron.$user.after"
    crontab -u "$user" "$dir/cron.$user.after" && printf '  cron %s: commented out lines%s\n' "$user" "${cron_drop[$user]}"
  done

  local db sfx
  for db in "${ATHENA_DBS[@]}"; do
    for sfx in "" -wal -shm; do [[ -f "$db$sfx" ]] && cp -a "$db$sfx" "$dir/athena-memory/"; done
  done
  ok "ATHENA's memory databases copied to $dir/athena-memory"
  ln -sfn "$stamp" "$STATE_ROOT/latest"

  say "Waiting 65 s (past one watchdog interval) to check nothing restarts the old stack"
  sleep 65
  local fail=0 s
  for u in "${present[@]}"; do
    s=$(systemctl is-active "$u")
    [[ "$s" == active || "$s" == activating || "$s" == reloading ]] && { warn "$u is $s again"; fail=1; }
  done
  if [[ -n "$(old_listeners)" ]]; then warn "the old stack still holds ports:"; old_listeners | sed 's/^/    /'; fail=1; fi
  (( fail )) || ok "old stack stopped and still down after 65 s"

  while IFS=$'\t' read -r k s; do
    [[ "$s" == active ]] || continue
    if systemctl is-active -q "$k"; then ok "$k still running"; else warn "$k was running and is now $(systemctl is-active "$k")"; fail=1; fi
  done < "$dir/keep-before.tsv"
  local missing
  missing=$(comm -23 "$dir/containers-before.txt" <(docker ps --format '{{.Names}}' 2>/dev/null | sort))
  if [[ -n "$missing" ]]; then warn "containers no longer running: $missing"; fail=1; else ok "all containers still running"; fi
  # Compare which kept units listen, not exact ports: some (tailscaled) use changing ports.
  local gone
  gone=$(comm -23 \
    <(awk 'NR==FNR{old[$1]; next} !($3 in old) && $3 != "-" {print $3}' <(printf '%s\n' "${OLD_UNITS[@]}") "$dir/listeners-before.txt" | sort -u) \
    <(listeners | awk '{print $3}' | sort -u))
  if [[ -n "$gone" ]]; then warn "kept apps no longer listening: $(tr '\n' ' ' <<<"$gone")"; fail=1; else ok "every kept app still listening"; fi
  if [[ "$m3u_before" == 200 ]]; then
    s=$(curl -s -m 5 -o /dev/null -w '%{http_code}' http://127.0.0.1:8088/iptv.m3u 2>/dev/null || true)
    if [[ "$s" == 200 ]]; then ok "IPTV playlist still served"; else warn "IPTV playlist now returns HTTP $s"; fail=1; fi
  fi
  printf ' RAM available: %s MB before, %s MB now\n' "$(cat "$dir/mem-before.txt")" "$(mem_avail)"

  if (( fail )); then
    printf '\nSomething above is wrong. Put the old stack back with:\n  sudo bash %s rollback\nLog: %s/stop.log\n' "$0" "$dir"
    exit 1
  fi
  if (( GO )); then
    printf '\nOld stack is off and blocked; nothing was deleted. Undo any time with: sudo bash %s rollback\n' "$0"
  else
    printf '\nOld stack is off and blocked; nothing was deleted. Undo any time with:\n  sudo bash %s rollback\nNext: sudo bash %s opt\nLog: %s/stop.log\n' "$0" "$0" "$dir"
  fi
}

# True when the latest "stop" is still in force: every unit it stopped is masked.
stopped_already() {
  local d u en act
  d=$(readlink -f "$STATE_ROOT/latest" 2>/dev/null) || return 1
  [[ -f "$d/units.tsv" && ! -f "$d/ROLLED_BACK" ]] || return 1
  while IFS=$'\t' read -r u en act; do
    [[ "$(systemctl is-enabled "$u" 2>/dev/null)" == masked ]] || return 1
  done < "$d/units.tsv"
}

go() {
  guard
  local dir unit tailpid result
  if stopped_already; then
    ok "the old stack is already stopped ($(readlink -f "$STATE_ROOT/latest")); carrying on"
  else
    exec 8>&1 7>&2
    GO=1
    stop_old
    exec 1>&8 2>&7 8>&- 7>&-
  fi
  dir=$(readlink -f "$STATE_ROOT/latest")
  unit="sc-cutover-$(date +%H%M%S)"
  rm -f "$dir/RESULT"
  : >> "$dir/install.log"
  local from
  from=$(stat -c %s "$dir/install.log")
  say "Installing and testing v3 in the background as $unit (20-40 min: image, model, whisper build)"
  printf '  If SSH drops, it keeps going. Reconnect and watch with:\n    sudo tail -f %s/install.log\n' "$dir"
  systemd-run --unit "$unit" --collect --quiet --working-directory="$REPO" \
    --setenv=HOME=/root --setenv=STATE_ROOT="$STATE_ROOT" \
    --setenv=TMPDIR=/mnt/orin-ai/tmp --setenv=PIP_CACHE_DIR=/mnt/orin-ai/cache/pip \
    /bin/bash "$REPO/tools/nanob_cutover.sh" _rest || die "could not start $unit"
  tail -c +$((from + 1)) -f "$dir/install.log" &
  tailpid=$!
  sleep 2
  while [[ "$(systemctl show "$unit" -p ActiveState --value 2>/dev/null)" =~ ^(active|activating|reloading)$ ]]; do sleep 5; done
  sleep 1
  kill "$tailpid" 2>/dev/null; wait "$tailpid" 2>/dev/null
  result=$(cat "$dir/RESULT" 2>/dev/null || echo "FAIL no result written; see $dir/install.log")
  say "Result: $result"
  if [[ "$result" == PASS* ]]; then
    printf 'v3 is installed, passed the text test and starts at boot.\nNext: sudo reboot, then: cd ~/sc-v3 && sudo bash tools/nanob_cutover.sh verify\n'
  else
    printf 'v3 is not ready; the old stack stays stopped. Send %s/install.log to Claude.\n' "$dir"
    printf 'Run "go" again after a fix (it resumes), or put ATHENA back: sudo bash %s rollback\n' "$0"
    exit 1
  fi
}

# The unattended half of "go", run by systemd-run so an SSH drop cannot kill it.
rest() {
  guard
  local dir code i restarts
  dir=$(readlink -f "$STATE_ROOT/latest") || exit 1
  RESULT_FILE="$dir/RESULT"
  exec >>"$dir/install.log" 2>&1
  say "v3 install run started $(date -Is)"
  say "1/5 /opt/sc on the NVMe"
  opt_apply
  if [[ -f "$dir/INSTALLED" && -x /opt/sc/venv/bin/python ]]; then
    say "2-3/5 v3 already installed by an earlier run ($(cat "$dir/INSTALLED")); skipping"
  else
    say "2/5 install v3: dry run"
    bash "$REPO/deploy/v3/install.sh" --users "$SC_USERS" --voice --dry-run || die "the installer's dry run refused (see above)"
    say "3/5 install v3"
    bash "$REPO/deploy/v3/install.sh" --users "$SC_USERS" --voice || die "the install failed (see above)"
    date > "$dir/INSTALLED"
  fi
  say "4/5 start the model server and the brain"
  sync; echo 1 > /proc/sys/vm/drop_caches   # the downloads fill the page cache; Tegra needs it free for the model
  systemctl start sc-llm.service sc-core.service || die "systemctl start sc-llm sc-core failed"
  code=000
  for i in $(seq 1 180); do
    code=$(curl -s -m 3 -o /dev/null -w '%{http_code}' http://127.0.0.1:8770/healthz 2>/dev/null || true)
    [[ "$code" == 200 ]] && break
    restarts=$(systemctl show sc-llm.service -p NRestarts --value 2>/dev/null)
    if (( ${restarts:-0} >= 3 )); then
      journalctl -u sc-llm.service -n 60 --no-pager
      dmesg 2>/dev/null | grep -iE 'nvmap|out of memory|oom' | tail -8
      die "sc-llm (the llama.cpp CUDA container) keeps failing to start ($restarts restarts); its log and any kernel memory errors are above"
    fi
    (( i % 12 == 0 )) && printf '  still loading (%d s, healthz %s)\n' $((i * 5)) "$code"
    sleep 5
  done
  if [[ "$code" != 200 ]]; then
    journalctl -u sc-llm.service -n 40 --no-pager
    journalctl -u sc-core.service -n 40 --no-pager
    die "v3 did not report healthy within 15 minutes (healthz $code); logs above"
  fi
  ok "v3 healthy"
  say "5/5 text test (B1: 10 turns, context, first token <= 2 s, reply <= 10 s)"
  # The text test talks as the owner, so its lines land in her memory: tools/sc_mind_clean.py --apply removes them.
  python3 "$REPO/tools/sc_acceptance.py" --user "$SC_USERS" --allow-owner --report "$dir/sc-acceptance.jsonl" text \
    || die "the B1 text test failed (numbers above)"
  say "enable v3 at boot"
  systemctl enable "${V3_UNITS[@]}" 2>&1 | sed 's/^/  /'
  systemctl start sc.target
  ok "sc.target enabled; sc-voice waits quietly until a USB speakerphone appears"
  printf 'PASS %s\n' "$(date -Is)" > "$RESULT_FILE"
}

verify() {
  guard
  local dir u en act s fail=0 code i missing removed=0
  dir=$(readlink -f "$STATE_ROOT/latest" 2>/dev/null) || die "no cutover state under $STATE_ROOT"
  say "After reboot: checks against $dir"
  while IFS=$'\t' read -r u en act; do
    if ! exists "$u"; then ok "$u removed"; removed=$((removed + 1)); continue; fi
    s=$(systemctl is-active "$u"); en=$(systemctl is-enabled "$u" 2>/dev/null)
    if [[ "$en" == masked && "$s" != active ]]; then ok "$u blocked ($s)"; else warn "$u is $s / $en"; fail=1; fi
  done < "$dir/units.tsv"
  code=000
  for i in $(seq 1 60); do
    code=$(curl -s -m 3 -o /dev/null -w '%{http_code}' http://127.0.0.1:8770/healthz 2>/dev/null || true)
    [[ "$code" == 200 ]] && break
    sleep 5
  done
  if [[ "$code" == 200 ]]; then ok "v3 healthy"; else warn "v3 healthz $code after 5 min"; fail=1; fi
  local n
  for u in "${V3_UNITS[@]}"; do
    s=$(systemctl is-active "$u")
    if [[ "$s" == active ]]; then ok "$u active"; continue; fi
    n=$(systemctl show "$u" -p NRestarts --value 2>/dev/null)
    if (( ${n:-0} > 0 )); then warn "$u is $s and crash-looping ($n restarts): journalctl -u $u -n 40"
    else warn "$u is $s"; fi
    fail=1
  done
  for u in "${V3_OPTIONAL[@]}"; do
    exists "$u" || continue
    if systemctl is-active -q "$u"; then ok "$u active"; else warn "$u is $(systemctl is-active "$u")"; fail=1; fi
  done
  if exists sc-avatar.service; then
    code=$(curl -s -m 5 -o /dev/null -w '%{http_code}' http://127.0.0.1:8780/ || true)
    if [[ "$code" == 200 ]]; then ok "ATHENA screen answers on :8780"; else warn "ATHENA on :8780 answered '$code'"; fail=1; fi
    code=$(curl -s -m 10 -o /dev/null -w '%{http_code}' http://127.0.0.1:8780/api/models || true)
    if [[ "$code" == 200 ]]; then ok "ATHENA model picker answers"; else warn "ATHENA /api/models answered '$code' (sc-model-picker's API on :8773?)"; fail=1; fi
    if [[ -f /etc/sc/tls/ca.crt ]]; then
      code=$(curl -s -m 5 --cacert /etc/sc/tls/ca.crt -o /dev/null -w '%{http_code}' https://localhost:8781/ || true)
      if [[ "$code" == 200 ]]; then ok "ATHENA HTTPS answers on :8781"; else warn "ATHENA HTTPS on :8781 answered '$code'"; fail=1; fi
    fi
  fi
  if exists sc-agent.service; then
    code=$(curl -s -m 5 -o /dev/null -w '%{http_code}' http://127.0.0.1:11434/api/tags || true)
    if [[ "$code" == 200 ]]; then ok "Home Assistant agent (Ollama API) answers on :11434"; else warn "agent on :11434 answered '$code'"; fail=1; fi
  fi
  if exists sc-wyoming.service; then
    if timeout 3 bash -c 'exec 3<>/dev/tcp/127.0.0.1/10300' 2>/dev/null; then ok "Wyoming speech-to-text listens on :10300"; else warn "nothing on :10300 (sc-wyoming)"; fail=1; fi
  fi
  while IFS=$'\t' read -r u s; do
    [[ "$s" == active ]] || continue
    if in_list "$u" "${RETIRED_KEEP[@]}" && ! exists "$u"; then ok "$u retired"; continue; fi
    systemctl is-active -q "$u" && ok "$u running" || { warn "$u is $(systemctl is-active "$u")"; fail=1; }
  done < "$dir/keep-before.tsv"
  if [[ -f "$dir/CLEANED" ]]; then
    for u in "${ONE_DASHBOARD_OFF[@]}"; do
      exists "$u" || continue
      if systemctl is-active -q "$u" || systemctl is-enabled -q "$u" 2>/dev/null; then
        warn "$u is on: KEEP is the one dashboard (systemctl disable --now $u)"; fail=1
      else ok "$u off (KEEP is the one dashboard)"; fi
    done
    local newest age_h
    if systemctl is-active -q "$BACKUP_TIMER"; then ok "$BACKUP_TIMER active"; else warn "$BACKUP_TIMER is $(systemctl is-active "$BACKUP_TIMER")"; fail=1; fi
    newest=$(ls -1t "$BACKUP_DIR"/sc-*.tar.age 2>/dev/null | head -1)
    if [[ -n "$newest" ]]; then
      age_h=$(( ($(date +%s) - $(stat -c %Y "$newest")) / 3600 ))
      if (( age_h <= 48 )); then ok "v3 backup $(basename "$newest") (${age_h} h old)"
      else warn "newest v3 backup is ${age_h} h old: journalctl -u sc-backup -n 20"; fail=1; fi
    else warn "no v3 backup in $BACKUP_DIR yet: sudo systemctl start sc-backup"; fail=1; fi
  fi
  missing=$(comm -23 "$dir/containers-before.txt" <(docker ps --format '{{.Names}}' 2>/dev/null | sort))
  [[ -z "$missing" ]] && ok "all containers running" || { warn "containers not running: $missing"; fail=1; }
  # Ports can change across a reboot, so compare which kept units listen at all. Some only bind
  # once the WiFi is up (tailscaled bound ~10 s after the v3 check passed), so allow 2 minutes.
  for i in $(seq 1 24); do
    missing=$(comm -23 \
      <(awk 'NR==FNR{old[$1]; next} !($3 in old) && $3 != "-" {print $3}' <(printf '%s\n' "${OLD_UNITS[@]}") "$dir/listeners-before.txt" | sort -u) \
      <(listeners | awk '{print $3}' | sort -u))
    [[ -z "$missing" ]] && break
    sleep 5
  done
  [[ -z "$missing" ]] && ok "every kept app is listening" || { warn "no longer listening: $(tr '\n' ' ' <<<"$missing")"; fail=1; }
  code=$(curl -s -m 5 -o /dev/null -w '%{http_code}' http://127.0.0.1:8088/iptv.m3u 2>/dev/null || true)
  [[ "$code" == 200 ]] && ok "IPTV playlist served" || { warn "IPTV playlist HTTP $code"; fail=1; }
  say "text test after reboot"
  python3 "$REPO/tools/sc_acceptance.py" --user "$SC_USERS" --allow-owner --report "$dir/sc-acceptance.jsonl" text || fail=1
  printf ' RAM available: %s MB\n' "$(mem_avail)"
  if (( fail )); then say "Result: FAIL (see the !! lines)"; exit 1; fi
  date -Is > "$dir/VERIFIED"
  if (( removed == $(wc -l < "$dir/units.tsv") )); then
    say "Result: PASS. v3 is running and the old stack is gone."
  else
    say "Result: PASS. The cutover holds across a reboot. Next: send this output to Claude for the delete step."
  fi
}

rollback() {
  guard
  local dir
  dir=$(readlink -f "$STATE_ROOT/latest" 2>/dev/null) || die "no cutover state under $STATE_ROOT"
  [[ -f "$dir/units.tsv" ]] || die "$dir has no units.tsv; nothing to roll back"
  [[ -f "$dir/ROLLED_BACK" ]] && die "$dir was already rolled back"
  exec > >(tee -a "$dir/rollback.log") 2>&1
  say "Rollback of $dir"
  ask "Type rollback to put the old stack back:"
  [[ "$ANSWER" == rollback ]] || die "not confirmed. Nothing was changed."

  local u en act f user
  while IFS=$'\t' read -r u en act; do systemctl unmask "$u" >/dev/null 2>&1 || true; done < "$dir/units.tsv"
  for f in "$dir/units/"*; do
    [[ -e "$f" || -L "$f" ]] || continue
    if [[ -e "$SYSTEMD_ETC/$(basename "$f")" ]]; then warn "$SYSTEMD_ETC/$(basename "$f") exists; left $f where it is"
    else mv "$f" "$SYSTEMD_ETC/" && printf '  restored %s\n' "$SYSTEMD_ETC/$(basename "$f")"; fi
  done
  systemctl daemon-reload
  while IFS=$'\t' read -r u en act; do
    [[ "$en" == enabled ]] && systemctl enable "$u" >/dev/null 2>&1 && printf '  enabled %s\n' "$u"
  done < "$dir/units.tsv"
  local order=()
  while IFS=$'\t' read -r u en act; do [[ "$act" == active ]] && order=("$u" "${order[@]}"); done < "$dir/units.tsv"
  for u in "${order[@]}"; do systemctl start "$u" && printf '  started %s\n' "$u" || warn "could not start $u"; done

  for user in "${CRON_USERS[@]}"; do
    [[ -f "$dir/cron.$user.after" ]] || continue
    if ! diff -q <(crontab -l -u "$user" 2>/dev/null) "$dir/cron.$user.after" >/dev/null; then
      warn "$user's crontab changed since the cutover; restoring it anyway would undo that"
      ask "    restore $user's crontab from before the cutover? [y/N]"
      [[ "${ANSWER,,}" == y* ]] || continue
    fi
    crontab -u "$user" "$dir/cron.$user.before" && printf '  restored crontab for %s\n' "$user"
  done
  date > "$dir/ROLLED_BACK"
  sleep 5
  say "Old stack now"
  while IFS=$'\t' read -r u en act; do printf '  %-28s %s (was %s)\n' "$u" "$(systemctl is-active "$u")" "$act"; done < "$dir/units.tsv"
}

# /opt/sc must be the bind mount of $OPT_SRC on the NVMe that holds /mnt/orin-ai: same device
# (MAJ:MIN), and that subdirectory as its root. Anything else (another disk, another directory,
# a tmpfs) is refused: v3 would install onto, or run from, the wrong place.
opt_mount_ok() {
  local nvme_dev want_root got_dev got_root
  nvme_dev=$(findmnt -n -o SOURCE /mnt/orin-ai 2>/dev/null)
  [[ "$nvme_dev" == /dev/nvme* ]] || { warn "/mnt/orin-ai is on ${nvme_dev:-nothing}, not an NVMe device"; return 1; }
  want_root=${OPT_SRC#/mnt/orin-ai}
  [[ "$want_root" != "$OPT_SRC" ]] || { warn "OPT_SRC $OPT_SRC is not under /mnt/orin-ai"; return 1; }
  local nvme_majmin
  nvme_majmin=$(findmnt -n -o MAJ:MIN /mnt/orin-ai | tr -d '[:space:]')
  got_dev=$(findmnt -n -o MAJ:MIN /opt/sc 2>/dev/null | tr -d '[:space:]')
  got_root=$(findmnt -n -o FSROOT /opt/sc 2>/dev/null)
  if [[ "$got_dev" != "$nvme_majmin" || "$got_root" != "$want_root" ]]; then
    warn "/opt/sc is $(findmnt -n -o SOURCE /opt/sc 2>/dev/null) (device ${got_dev:-?}, root ${got_root:-?});" \
         "expected $OPT_SRC on $nvme_dev (device $nvme_majmin, root $want_root)"
    return 1
  fi
}

opt() {
  guard
  mountpoint -q /mnt/orin-ai || die "/mnt/orin-ai is not mounted"
  if mountpoint -q /opt/sc; then
    opt_mount_ok || die "/opt/sc is mounted from somewhere else. Nothing was changed."
    ok "/opt/sc is already mounted from $OPT_SRC:"; findmnt /opt/sc; df -h /opt/sc; return 0
  fi
  if [[ -d /opt/sc && -n "$(ls -A /opt/sc 2>/dev/null)" ]]; then
    die "/opt/sc exists, has files and is not a mount. Look at it before changing anything."
  fi
  say "Will put /opt/sc on the NVMe"
  printf '  mkdir %s /opt/sc /mnt/orin-ai/tmp /mnt/orin-ai/cache/pip\n  add to %s:\n    %s\n  mount /opt/sc\n' "$OPT_SRC" "$FSTAB" "$OPT_LINE"
  ask "Type opt to go ahead:"
  [[ "$ANSWER" == opt ]] || die "not confirmed. Nothing was changed."
  opt_apply
  printf '\nNext, from ~/sc-v3 (dry run first):\n'
  printf '  sudo env TMPDIR=/mnt/orin-ai/tmp PIP_CACHE_DIR=/mnt/orin-ai/cache/pip deploy/v3/install.sh --users %s --voice --dry-run\n' "$SC_USERS"
}

opt_apply() {
  mountpoint -q /mnt/orin-ai || die "/mnt/orin-ai is not mounted"
  mkdir -p /mnt/orin-ai/tmp /mnt/orin-ai/cache/pip
  if mountpoint -q /opt/sc; then
    opt_mount_ok || die "/opt/sc is mounted from somewhere else. Nothing was changed."
    ok "/opt/sc is on $(findmnt -n -o SOURCE /opt/sc)"; return 0
  fi
  if [[ -d /opt/sc && -n "$(ls -A /opt/sc 2>/dev/null)" ]]; then
    die "/opt/sc exists, has files and is not a mount. Look at it before changing anything."
  fi
  local existing
  existing=$(awk '$2 == "/opt/sc" && $1 !~ /^#/' "$FSTAB")
  if [[ -n "$existing" && "$(awk '{print $1}' <<<"$existing")" != "$OPT_SRC" ]]; then
    die "$FSTAB already mounts /opt/sc from somewhere else: $existing. Nothing was changed."
  fi
  local stamp backup
  stamp=$(date +%Y%m%d-%H%M%S)
  mkdir -p "$STATE_ROOT" && chmod 700 "$STATE_ROOT"
  backup="$STATE_ROOT/fstab.before-opt-$stamp"
  cp -a "$FSTAB" "$backup" || die "cannot back up $FSTAB"
  mkdir -p "$OPT_SRC" /opt/sc /mnt/orin-ai/tmp /mnt/orin-ai/cache/pip
  grep -qE '[[:space:]]/opt/sc[[:space:]]' "$FSTAB" || printf '%s\n' "$OPT_LINE" >> "$FSTAB"
  if [[ "$(diff "$backup" "$FSTAB" | grep -c '^>')" -gt 1 ]]; then
    cp -a "$backup" "$FSTAB"; die "unexpected fstab change; restored $FSTAB"
  fi
  systemctl daemon-reload
  if ! mount /opt/sc; then
    cp -a "$backup" "$FSTAB"; systemctl daemon-reload
    die "mount /opt/sc failed; $FSTAB restored from $backup"
  fi
  if ! opt_mount_ok; then
    umount /opt/sc; cp -a "$backup" "$FSTAB"; systemctl daemon-reload
    die "/opt/sc did not come up from $OPT_SRC on the NVMe; unmounted it and restored $FSTAB from $backup"
  fi
  ok "/opt/sc is on $(findmnt -n -o SOURCE /opt/sc)"
  df -h /opt/sc
}

case "${1:-}" in
  go|stop|rollback|opt) exec 9<"$TTY" || die "cannot read answers from $TTY" ;;&
  go) go ;;
  _rest) rest ;;
  verify) verify ;;
  status) status ;;
  stop) stop_old ;;
  rollback) rollback ;;
  opt) opt ;;
  *) sed -n '2,17p' "$0"; exit 2 ;;
esac
