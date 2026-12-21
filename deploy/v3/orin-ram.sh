#!/usr/bin/env bash
# orin-ram.sh: free the Orin's desktop RAM for Cortana, and put it back.
# The Orin's desktop (GNOME/X) holds up to ~865 MB that sc-llm could use (NVIDIA's upper bound).
# ATHENA is served over the network (:8780), so it keeps working with the desktop off;
# only a monitor plugged into the Orin itself goes to a text login.
#
#   sudo bash deploy/v3/orin-ram.sh report                 read-only: free RAM, the desktop's share,
#                                                          sc-* services and containers, largest first
#   sudo bash deploy/v3/orin-ram.sh [--dry-run] headless   boot to text mode and stop the display manager now;
#                                                          checks Cortana's services and ATHENA afterwards
#                                                          and puts the desktop back by itself if one fails
#   sudo bash deploy/v3/orin-ram.sh [--dry-run] desktop    put back the desktop exactly as the newest backup had it
#
# Backups go to /mnt/orin-ai/backups/orin-ram/<time>: the default boot target, the display managers that
# were on, and free RAM before and after. Audio, Bluetooth and printing are left alone (Cortana uses audio).
set -euo pipefail
export LC_ALL=C

SYSTEMCTL=${SC_SYSTEMCTL:-systemctl}
DOCKER=${SC_DOCKER:-docker}
MEMINFO=${SC_MEMINFO:-/proc/meminfo}
PROC=${SC_PROC:-/proc}
BACKUPS=${SC_ORIN_RAM_BACKUPS:-/mnt/orin-ai/backups/orin-ram}
ATHENA=${SC_ATHENA_URL:-http://127.0.0.1:8780/}
SETTLE=${SC_SETTLE:-8}
DMS=(gdm3 gdm lightdm sddm)
DESKTOP_PROCS='^(gnome-shell|Xorg|Xwayland|gdm-|gnome-|nautilus|gsd-|evolution|tracker-|ibus|pulseaudio|nvargus)'

DRY=0
say() { printf '%s\n' "$*"; }
die() { printf 'orin-ram: %s\n' "$*" >&2; exit 1; }
run() { if (( DRY )); then say "  would run: $*"; else "$@"; fi; }

avail_mb() { awk '/^MemAvailable:/ {printf "%d", $2/1024}' "$MEMINFO"; }
total_mb() { awk '/^MemTotal:/ {printf "%d", $2/1024}' "$MEMINFO"; }

need_root() { (( DRY )) || [[ $EUID -eq 0 || -n ${SC_SYSTEMCTL:-} ]] || die "run with sudo"; }

active_dms() {
  local d
  for d in "${DMS[@]}"; do
    if "$SYSTEMCTL" is-active --quiet "$d" 2>/dev/null; then printf '%s\n' "$d"; fi
  done
}

core_units() {
  # The sc-* units running right now: these must still run after the change.
  "$SYSTEMCTL" list-units --type=service --state=running --no-legend --plain 'sc-*' 2>/dev/null \
    | awk '{print $1}' | grep -E '^sc-' || true
}

desktop_rss_mb() {
  local total=0 pid comm rss
  for pid in "$PROC"/[0-9]*; do
    [[ -r $pid/comm && -r $pid/status ]] || continue
    comm=$(cat "$pid/comm" 2>/dev/null) || continue
    [[ $comm =~ $DESKTOP_PROCS ]] || continue
    rss=$(awk '/^VmRSS:/ {print $2}' "$pid/status" 2>/dev/null)
    total=$(( total + ${rss:-0} ))
  done
  printf '%d' $(( total / 1024 ))
}

cmd_report() {
  say "Orin memory: $(avail_mb) MB free of $(total_mb) MB"
  say "Boots to: $("$SYSTEMCTL" get-default 2>/dev/null || echo unknown)"
  local dms; dms=$(active_dms | tr '\n' ' ')
  say "Display manager running: ${dms:-none}"
  say "Desktop programs hold about $(desktop_rss_mb) MB"
  say "Services (MB, largest first):"
  local u m
  {
    for u in $("$SYSTEMCTL" list-units --type=service --state=running --no-legend --plain 'sc-*' 2>/dev/null | awk '{print $1}'); do
      m=$("$SYSTEMCTL" show -p MemoryCurrent --value "$u" 2>/dev/null || echo)
      [[ $m =~ ^[0-9]+$ ]] && printf '%d %s\n' $(( m / 1048576 )) "${u%.service}"
    done
    "$DOCKER" stats --no-stream --format '{{.Name}} {{.MemUsage}}' 2>/dev/null | while read -r n use _; do
      local v=${use%%[A-Za-z]*} unit=${use//[0-9.]/}
      case $unit in GiB*) awk -v v="$v" -v n="$n" 'BEGIN{printf "%d docker:%s\n", v*1024, n}' ;;
                    MiB*) awk -v v="$v" -v n="$n" 'BEGIN{printf "%d docker:%s\n", v, n}' ;; esac
    done
  } | sort -rn | head -15 | awk '{printf "  %6d  %s\n", $1, $2}'
}

check_after() {
  # $1 = file with the sc-* units that ran before. Returns non-zero if any stopped or ATHENA is down.
  local bad=0 u
  while read -r u; do
    [[ -z $u ]] && continue
    if ! "$SYSTEMCTL" is-active --quiet "$u"; then say "  CHECK FAIL: $u stopped"; bad=1; fi
  done < "$1"
  if curl -fsS -m 8 -o /dev/null "$ATHENA"; then say "  ATHENA answers at $ATHENA"
  else say "  CHECK FAIL: ATHENA does not answer at $ATHENA"; bad=1; fi
  return $bad
}

restore() {
  # $1 = backup dir
  local dir=$1 target d
  target=$(cat "$dir/default-target")
  run "$SYSTEMCTL" set-default "$target"
  while read -r d; do
    [[ -z $d ]] && continue
    run "$SYSTEMCTL" enable "$d"
    run "$SYSTEMCTL" start "$d"
  done < "$dir/display-managers"
}

cmd_headless() {
  need_root
  local target dms ts dir before after
  target=$("$SYSTEMCTL" get-default)
  dms=$(active_dms)
  if [[ $target != graphical.target && -z $dms ]]; then
    say "The Orin already boots to text mode and no display manager runs. Nothing to do."
    return 0
  fi
  before=$(avail_mb)
  ts=$(date +%Y%m%d-%H%M%S)
  dir=$BACKUPS/$ts
  say "Free RAM now: $before MB. Desktop programs hold about $(desktop_rss_mb) MB."
  if (( DRY )); then
    say "Dry run. It would save the boot target ($target) and display managers (${dms:-none}) to $dir, then:"
  else
    mkdir -p "$dir"
    printf '%s\n' "$target" > "$dir/default-target"
    printf '%s\n' "$dms" > "$dir/display-managers"
    core_units > "$dir/core-units"
    printf 'before_mb=%s\n' "$before" > "$dir/ram"
    say "Backup: $dir"
  fi
  run "$SYSTEMCTL" set-default multi-user.target
  local d
  for d in $dms; do run "$SYSTEMCTL" disable --now "$d"; done
  (( DRY )) && { say "Dry run done. Nothing changed."; return 0; }
  sleep "$SETTLE"
  after=$(avail_mb)
  printf 'after_mb=%s\n' "$after" >> "$dir/ram"
  if check_after "$dir/core-units"; then
    say "RESULT: PASS. Free RAM $before MB -> $after MB ($(( after - before )) MB more). Undo: sudo bash $0 desktop"
  else
    say "A check failed, so the desktop is going back."
    restore "$dir"
    say "RESULT: ROLLED BACK. Backup kept in $dir"
    return 1
  fi
}

cmd_desktop() {
  need_root
  local dir
  dir=$(ls -1d "$BACKUPS"/[0-9]*-[0-9]* 2>/dev/null | sort | tail -1 || true)
  if [[ -z $dir ]]; then
    say "No backup found, so the usual Jetson desktop goes back."
    run "$SYSTEMCTL" set-default graphical.target
    run "$SYSTEMCTL" enable gdm3
    run "$SYSTEMCTL" start gdm3
  else
    say "Putting back the desktop from $dir"
    restore "$dir"
  fi
  (( DRY )) && say "Dry run done. Nothing changed." || say "RESULT: PASS. Desktop back."
}

while [[ ${1:-} == --* ]]; do
  case $1 in --dry-run) DRY=1 ;; *) die "unknown option $1" ;; esac
  shift
done
case ${1:-report} in
  report) cmd_report ;;
  headless) cmd_headless ;;
  desktop) cmd_desktop ;;
  *) die "usage: orin-ram.sh [--dry-run] report|headless|desktop" ;;
esac
