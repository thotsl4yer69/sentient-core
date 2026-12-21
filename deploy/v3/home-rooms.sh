#!/usr/bin/env bash
# home-rooms.sh: teach the running Cortana the house's rooms and floors (21 Dec 2026 floor plan).
# Copies this checkout's sc/home.py over the installed one, checks it imports, restarts sc-core and
# checks /healthz. If anything fails it puts the old file back and restarts sc-core again.
# Nothing else is touched: no pip, no model change, no database change, sc-llm keeps running.
#
#   sudo bash deploy/v3/home-rooms.sh              back up, copy, restart sc-core, health check
#   sudo bash deploy/v3/home-rooms.sh --dry-run    say what it would do, change nothing
#   sudo bash deploy/v3/home-rooms.sh status       is the installed home.py this one? does the catalog carry rooms?
#   sudo bash deploy/v3/home-rooms.sh rollback     put back the newest backup
#   sudo bash deploy/v3/home-rooms.sh rollback DIR a specific backup
#
# The rooms themselves come from Home Assistant: KEEP's "publish what she can control" automation
# adds a "rooms" list (name, floor, aliases). Without it this code behaves exactly as before.
set -euo pipefail
export LC_ALL=C

PREFIX=${SC_PREFIX:-/opt/sc}
VENV=$PREFIX/venv
ETC=${SC_ETC:-/etc/sc}
BACKUPS=${SC_HOME_BACKUPS:-/mnt/orin-ai/backups/home-rooms}
HEALTH=${SC_HEALTH_URL:-}
REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
SRC=$REPO/sc/home.py

DRY=0; CMD=update; ARG=""
for a in "$@"; do
  case "$a" in
    --dry-run) DRY=1 ;;
    update|rollback|status) CMD=$a ;;
    -h|--help) sed -n '2,14p' "$0"; exit 0 ;;
    /*) ARG=$a ;;
    *) echo "unknown argument: $a (try --help)" >&2; exit 2 ;;
  esac
done

say()  { printf '\033[1m[home-rooms]\033[0m %s\n' "$*"; }
die()  { printf '\033[31m[home-rooms] ERROR:\033[0m %s\n' "$*" >&2; exit 1; }
run()  { if (( DRY )); then printf '  would run: %s\n' "$*"; else "$@"; fi; }

[[ $EUID -eq 0 || ${SC_DEPLOY_TEST:-0} == 1 ]] || die "run with sudo"
[[ -x $VENV/bin/python ]] || die "$VENV not found: this isn't a v3 Orin"
[[ -f $SRC ]] && grep -q 'def floors' "$SRC" || die "$SRC is not the rooms-aware home.py (run this from the home/floor-plan checkout)"

pkg_file() {
  (cd / && "$VENV/bin/python" -I -c 'import importlib.util
spec = importlib.util.find_spec("sc.home")
print(spec.origin if spec and spec.origin else "")') 2>/dev/null || true
}

health_url() {
  [[ -n $HEALTH ]] && { echo "$HEALTH"; return; }
  (cd / && SC_CONFIG="$ETC/sc.toml" "$VENV/bin/python" -I -c 'from sc.config import load_settings
s = load_settings()
print(("https" if s.tls_cert else "http") + f"://127.0.0.1:{s.bind_port}/healthz")' 2>/dev/null) \
    || echo "http://127.0.0.1:8770/healthz"
}

healthy() {
  local _ url code
  url=$(health_url)
  for _ in $(seq 1 "${SC_HOME_HEALTH_TRIES:-45}"); do
    code=$(curl -sk --max-time 5 -o /dev/null -w '%{http_code}' "$url" 2>/dev/null || true)
    [[ $code =~ ^(200|401|403)$ ]] && return 0
    sleep 2
  done
  return 1
}

imports_ok() {
  (cd / && "$VENV/bin/python" -I -c 'import json, sc.home as h
c = h.Catalog.parse(json.dumps({"items": [], "rooms": [{"name": "Lounge", "floor": "Ground Floor"}]}))
assert c.floors() == [("Ground Floor", ["Lounge"])]') >/dev/null 2>&1
}

DEST=$(pkg_file)
[[ -n $DEST && -f $DEST ]] || die "can't find the installed sc/home.py"

if [[ $CMD == status ]]; then
  if cmp -s "$SRC" "$DEST"; then say "installed home.py matches this checkout (rooms-aware)"
  elif grep -q 'def floors' "$DEST"; then say "installed home.py is rooms-aware but differs from this checkout"
  else say "installed home.py doesn't know rooms yet"; fi
  if command -v mosquitto_sub >/dev/null 2>&1; then
    n=$(timeout 5 mosquitto_sub -C 1 -t sc/home/catalog 2>/dev/null \
        | "$VENV/bin/python" -I -c 'import json, sys
try: print(len(json.load(sys.stdin).get("rooms") or []))
except Exception: print("?")' || echo "?")
    say "rooms in Home Assistant's catalog: $n"
  fi
  exit 0
fi

if [[ $CMD == rollback ]]; then
  from=${ARG:-$(ls -d "$BACKUPS"/*/ 2>/dev/null | sort | tail -n 1)}
  from=${from%/}
  [[ -n $from && -f $from/home.py ]] || die "no backup found under $BACKUPS"
  say "putting back $from/home.py"
  run cp -a "$from/home.py" "$DEST"
  run systemctl restart sc-core.service
  (( DRY )) && { say "dry run: nothing changed"; exit 0; }
  healthy || die "sc-core didn't answer after rollback: journalctl -u sc-core -n 50"
  say "rolled back, sc-core healthy"
  exit 0
fi

if cmp -s "$SRC" "$DEST"; then say "already installed: nothing to do"; exit 0; fi
STAMP=$(date +%Y%m%d-%H%M%S)
BK=$BACKUPS/$STAMP
say "installing $(git -C "$REPO" rev-parse --short HEAD 2>/dev/null || echo '?') sc/home.py -> $DEST"
run install -d -m 0700 "$BK"
run cp -a "$DEST" "$BK/home.py"
run cp --no-preserve=mode,ownership "$SRC" "$DEST"
if (( DRY )); then
  printf '  would run: systemctl restart sc-core.service\n'
  say "dry run: nothing changed"; exit 0
fi
undo() {
  say "$1: putting the old home.py back"
  cp -a "$BK/home.py" "$DEST"
  systemctl restart sc-core.service
  if healthy; then die "rolled back; sc-core is healthy on the old code"; fi
  die "rolled back but sc-core isn't answering: journalctl -u sc-core -n 50"
}
imports_ok || undo "the new home.py doesn't import against the installed package"
systemctl restart sc-core.service
healthy || undo "sc-core didn't come back healthy"
say "done: sc-core healthy. Undo: sudo bash deploy/v3/home-rooms.sh rollback"
