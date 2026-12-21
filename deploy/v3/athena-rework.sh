#!/usr/bin/env bash
# athena-rework.sh: put the reworked ATHENA screen and the honest Orin status on a running Orin.
#
#   sudo bash deploy/v3/athena-rework.sh --dry-run       say what it would do, change nothing
#   sudo bash deploy/v3/athena-rework.sh                 do it, check it, roll back by itself if a check fails
#   sudo bash deploy/v3/athena-rework.sh rollback        put back the newest backup
#   sudo bash deploy/v3/athena-rework.sh rollback DIR    a specific backup
#
# What it changes, after a backup of each thing into /mnt/orin-ai/backups/athena-rework/<time>:
#   1. The page: deploy/v3/athena-update.sh (Cortana only, dark theme, Settings sheet), and
#      sc/apps.py + sc/agent.py in the installed package (honest status, GPU size in /api/ps).
#   2. One address: if this Orin can get a Tailscale certificate (`tailscale cert`; HTTPS must be on in
#      the tailnet's admin page), ATHENA serves it on :8781 and every page load goes to
#      https://<orin>.<tailnet>.ts.net:8781/. A weekly timer renews it. Without one, nothing changes
#      here: the self-made certificate stays and there is no redirect.
#   3. sc-voice: off until a USB sound card is plugged in (a udev rule starts it), so it stops
#      showing as running with no microphone.
#   4. sc-feed (1312 WIRE): stopped, disabled and its unit file removed (kept in the backup).
#   5. Restarts sc-apps, sc-agent and sc-avatar only. sc-core, sc-llm, the models and the database
#      are not touched.
set -euo pipefail
export LC_ALL=C

PREFIX=${SC_PREFIX:-/opt/sc}
VENV=$PREFIX/venv
ETC=${SC_ETC:-/etc/sc}
NVME=${SC_NVME:-/mnt/orin-ai}
BACKUPS=${SC_REWORK_BACKUPS:-$NVME/backups/athena-rework}
UNITDIR=${SC_UNIT_DIR:-/etc/systemd/system}
UDEVDIR=${SC_UDEV_DIR:-/etc/udev/rules.d}
SBIN=${SC_SBIN:-/usr/local/sbin}
URL=${SC_ATHENA_URL:-http://127.0.0.1:8780}
AGENT=${SC_AGENT_URL:-http://127.0.0.1:11434}
WAIT=${SC_WAIT_S:-60}
REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
ATHENA_UPDATE=${SC_ATHENA_UPDATE:-$REPO/deploy/v3/athena-update.sh}
DROPDIR=$UNITDIR/sc-avatar.service.d
DROP=$DROPDIR/50-one-address.conf
UDEV_RULE=$UDEVDIR/99-sc-voice.rules
TLS=$ETC/tls

DRY=0; CMD=apply; ARG=""
for a in "$@"; do
  case "$a" in
    --dry-run) DRY=1 ;;
    apply|rollback) CMD=$a ;;
    -h|--help) sed -n '2,22p' "$0"; exit 0 ;;
    /*) ARG=$a ;;
    *) echo "unknown argument: $a (try --help)" >&2; exit 2 ;;
  esac
done

say()  { printf '\033[1m[athena-rework]\033[0m %s\n' "$*"; }
warn() { printf '\033[33m[athena-rework]\033[0m %s\n' "$*"; }
die()  { printf '\033[31m[athena-rework] ERROR:\033[0m %s\n' "$*" >&2; exit 1; }
run()  { if (( DRY )); then printf '  would run: %s\n' "$*"; else "$@"; fi; }
py()   { (cd / && "$VENV/bin/python" -I "$@"); }

[[ $EUID -eq 0 || -n ${SC_DEPLOY_TEST:-} ]] || die "run with sudo"
[[ -x $VENV/bin/python ]] || die "$VENV not found: this isn't a v3 Orin"

pkg_dir() {  # where the installed sc package lives (sc/apps.py, sc/agent.py)
  if [[ -n ${SC_PKG_DIR:-} ]]; then echo "$SC_PKG_DIR"; return; fi
  py -c 'import importlib.util, pathlib
s = importlib.util.find_spec("sc")
print(pathlib.Path(s.origin).parent if s and s.origin else "")'
}

get_json() {  # get_json URL EXPR: print EXPR evaluated on the JSON at URL (j), or nothing
  py - "$1" "$2" <<'PY' 2>/dev/null || true
import json, sys, urllib.request
with urllib.request.urlopen(sys.argv[1], timeout=10) as r:
    j = json.load(r)
print(eval(sys.argv[2], {}, {"j": j}))
PY
}

wait_for() {  # wait_for URL: until it answers
  local _
  for _ in $(seq 1 "$WAIT"); do
    [[ -n $(get_json "$1" '1') ]] && return 0
    sleep 1
  done
  return 1
}

ts_name() {  # this Orin's tailnet DNS name, or nothing
  command -v tailscale >/dev/null 2>&1 || return 0
  tailscale status --json 2>/dev/null | py -c 'import json, sys
try:
    print((json.load(sys.stdin).get("Self") or {}).get("DNSName", "").rstrip("."))
except ValueError:
    pass' 2>/dev/null || true
}

state_of() { systemctl is-enabled "$1" 2>/dev/null || true; }

# ── rollback ──────────────────────────────────────────────────────────────
rollback() {
  local from=$1
  [[ -n $from && -f $from/manifest ]] || die "no backup with a manifest in ${from:-$BACKUPS}"
  say "putting back $from"
  m() { sed -n "s/^$1=//p" "$from/manifest" | tail -n 1; }
  local pkg; pkg=$(m pkg)
  for f in apps.py agent.py; do
    [[ -f $from/py/$f && -n $pkg ]] && run cp -a "$from/py/$f" "$pkg/$f"
  done
  if [[ -f $from/sc-feed.service ]]; then
    run install -m 0644 "$from/sc-feed.service" "$UNITDIR/sc-feed.service"
  fi
  run rm -f "$UDEV_RULE"
  if [[ -f $from/99-sc-voice.rules ]]; then run install -m 0644 "$from/99-sc-voice.rules" "$UDEV_RULE"; fi
  run rm -f "$DROP" "$UNITDIR/sc-avatar-cert.service" "$UNITDIR/sc-avatar-cert.timer" "$SBIN/sc-avatar-cert"
  [[ -f $from/50-one-address.conf ]] && run install -m 0644 "$from/50-one-address.conf" "$DROP"
  [[ -f $from/apps.hide ]] && run cp -a "$from/apps.hide" "$ETC/apps.hide"
  if [[ -f $from/no-apps.hide ]]; then run rm -f "$ETC/apps.hide"; fi
  run systemctl daemon-reload
  command -v udevadm >/dev/null 2>&1 && run udevadm control --reload || true
  [[ $(m timer) == installed ]] && run systemctl disable --now sc-avatar-cert.timer 2>/dev/null || true
  case $(m voice) in enabled) run systemctl enable sc-voice.service; run systemctl restart sc-voice.service ;; esac
  case $(m feed) in enabled) run systemctl enable --now sc-feed.service ;; esac
  if [[ -d $from/athena-update ]]; then
    local au; au=$(find "$from/athena-update" -mindepth 1 -maxdepth 1 -type d | sort | tail -n 1)
    if [[ -n $au ]]; then
      run env SC_ATHENA_BACKUPS="$from/athena-update" bash "$ATHENA_UPDATE" rollback "$au"
    fi
  fi
  run systemctl restart sc-apps.service sc-agent.service sc-avatar.service
  say "rolled back. The old Orin apps entities come back in Home Assistant when sc-apps reconnects."
}

if [[ $CMD == rollback ]]; then
  from=${ARG:-$(find "$BACKUPS" -mindepth 1 -maxdepth 1 -type d 2>/dev/null | sort | tail -n 1)}
  rollback "${from%/}"
  exit 0
fi

# ── apply ─────────────────────────────────────────────────────────────────
[[ -f $REPO/sc/apps.py && -f $REPO/sc/avatar/web/index.html && -x $(command -v systemctl) ]] \
  || die "run this from a sentient-core checkout on the Orin"
grep -q 'id="settings"' "$REPO/sc/avatar/web/index.html" || die "this checkout doesn't have the reworked page (git checkout athena-rework)"
PKG=$(pkg_dir)
[[ -n $PKG && -f $PKG/apps.py ]] || die "can't find the installed sc package (got '${PKG:-nothing}')"
STAMP=$(date +%Y%m%d-%H%M%S)
B=$BACKUPS/$STAMP
TSNAME=$(ts_name)
say "checkout:  $REPO ($(git -C "$REPO" rev-parse --short HEAD 2>/dev/null || echo 'no git'))"
say "package:   $PKG"
say "backup to: $B"
if [[ -n $TSNAME ]]; then say "tailnet name: $TSNAME"; else warn "no Tailscale name: ATHENA keeps its two addresses for now"; fi

run mkdir -p "$B/py"
MANIFEST=$B/manifest
note() { if (( DRY )); then :; else echo "$1" >> "$MANIFEST"; fi; }
note "pkg=$PKG"

# 1. package files
for f in apps.py agent.py; do
  run cp -a "$PKG/$f" "$B/py/$f"
  run install -m 0644 "$REPO/sc/$f" "$PKG/$f"
done
if [[ -f $ETC/apps.hide ]]; then run cp -a "$ETC/apps.hide" "$B/apps.hide"; else run touch "$B/no-apps.hide"; fi

# 2. sc-feed (1312 WIRE): off for good
feed=$(state_of sc-feed.service); note "feed=$feed"
if [[ -f $UNITDIR/sc-feed.service ]]; then
  say "sc-feed ($feed): stopping, disabling and removing its unit (kept in the backup)"
  run cp -a "$UNITDIR/sc-feed.service" "$B/sc-feed.service"
  run systemctl disable --now sc-feed.service
  run rm -f "$UNITDIR/sc-feed.service"
else
  say "sc-feed: no unit file, nothing to remove"
fi

# 3. sc-voice: started by udev when a USB sound card appears
voice=$(state_of sc-voice.service); note "voice=$voice"
[[ -f $UDEV_RULE ]] && run cp -a "$UDEV_RULE" "$B/99-sc-voice.rules"
say "sc-voice ($voice): off until a USB sound card is plugged in"
run install -m 0644 "$REPO/deploy/v3/voice/99-sc-voice.rules" "$UDEV_RULE"
if [[ $voice == enabled ]]; then run systemctl disable --now sc-voice.service; fi

# 4. one address with a Tailscale certificate
[[ -f $DROP ]] && run cp -a "$DROP" "$B/50-one-address.conf"
timer=none
if [[ -n $TSNAME ]]; then
  if (( DRY )); then
    say "would ask Tailscale for a certificate for $TSNAME (needs HTTPS on in the tailnet admin page)"
  elif SC_TLS_DIR="$TLS" bash "$REPO/deploy/v3/sc-avatar-cert.sh" "$TSNAME" --no-restart; then
    say "Tailscale certificate for $TSNAME installed in $TLS"
    install -d -m 0755 "$DROPDIR"
    cat > "$DROP" <<EOF
# written by deploy/v3/athena-rework.sh: one ATHENA address, with a Tailscale certificate
[Service]
Environment=SC_AVATAR_TLS_CERT=$TLS/ts.crt SC_AVATAR_TLS_KEY=$TLS/ts.key
Environment=SC_AVATAR_URL=https://$TSNAME:8781/
EOF
    install -m 0755 "$REPO/deploy/v3/sc-avatar-cert.sh" "$SBIN/sc-avatar-cert"
    install -m 0644 "$REPO/deploy/v3/units/sc-avatar-cert.service" "$UNITDIR/sc-avatar-cert.service"
    install -m 0644 "$REPO/deploy/v3/units/sc-avatar-cert.timer" "$UNITDIR/sc-avatar-cert.timer"
    timer=installed
  else
    warn "Tailscale gave no certificate (is HTTPS on for the tailnet?): ATHENA keeps its two addresses"
  fi
fi
note "timer=$timer"
run systemctl daemon-reload
if command -v udevadm >/dev/null 2>&1; then
  run udevadm control --reload
  run udevadm trigger --subsystem-match=sound --action=add  # starts sc-voice now if a USB card is in
fi
[[ $timer == installed ]] && run systemctl enable --now sc-avatar-cert.timer

# 5. the page (its own backup goes inside this one), then the three services
if (( DRY )); then
  say "the page, as athena-update.sh --dry-run sees it:"
  env SC_ATHENA_BACKUPS="$B/athena-update" bash "$ATHENA_UPDATE" --dry-run
else
  env SC_ATHENA_BACKUPS="$B/athena-update" bash "$ATHENA_UPDATE"
fi
run systemctl restart sc-apps.service sc-agent.service sc-avatar.service
if (( DRY )); then say "dry run: nothing changed"; exit 0; fi

# ── checks ────────────────────────────────────────────────────────────────
fail=""
wait_for "$URL/healthz" || fail="sc-avatar didn't answer"
if [[ -z $fail ]]; then
  page=$(py - "$URL/?here" <<'PY' 2>/dev/null || true
import sys, urllib.request
with urllib.request.urlopen(sys.argv[1], timeout=10) as r:
    print("new" if b'id="settings"' in r.read() else "old")
PY
)
  [[ $page == new ]] || fail="sc-avatar serves the old page"
fi
summary=$(get_json "$URL/api/apps" 'j["summary"]')
gpu=$(get_json "$URL/api/status" 'j.get("gpu_pct", "none")')
[[ -z $fail && -z $summary ]] && fail="ATHENA's service status doesn't answer"
vram=""
for _ in $(seq 1 "$WAIT"); do
  vram=$(get_json "$AGENT/api/ps" 'j["models"][0]["size_vram"]')
  [[ -n $vram ]] && break
  sleep 1
done
[[ -z $fail && -z $vram ]] && fail="sc-agent (Home Assistant's Cortana) didn't answer"
if [[ -n $fail ]]; then
  warn "$fail: rolling back"
  rollback "$B"
  die "$fail (rolled back; journalctl -u sc-avatar -u sc-agent -u sc-apps -n 80)"
fi
say "services: $summary"
say "GPU load now: ${gpu}%   model on the GPU per /api/ps: $(( ${vram:-0} / 1048576 )) MB"
say "sc-voice: $(systemctl is-active sc-voice.service 2>/dev/null || true) (starts by itself when a USB sound card is plugged in)"
if [[ $timer == installed ]]; then
  say "ATHENA's one address: https://$TSNAME:8781/ (phones and PCs need the Tailscale app)"
  say "a device without Tailscale can still use http://192.168.1.160:8780/?here"
else
  say "ATHENA: http://192.168.1.160:8780/ and https://192.168.1.160:8781/ as before"
fi
say "Reload ATHENA once with Ctrl+Shift+R. Undo everything: sudo bash $0 rollback"
