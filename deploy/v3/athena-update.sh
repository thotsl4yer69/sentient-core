#!/usr/bin/env bash
# athena-update.sh: put this checkout's ATHENA page (sc/avatar/web: moves, avatar, scripts) on the
# Orin, with a backup first. Touches only sc-avatar: the page it serves and, when that page is the
# installed package's, sc/avatar/*.py beside it. sc-core, the models and the database are left alone,
# and only sc-avatar is restarted.
#
#   sudo bash deploy/v3/athena-update.sh              back up, copy, restart sc-avatar, check it serves the new moves
#   sudo bash deploy/v3/athena-update.sh --dry-run    say what it would do, change nothing
#   sudo bash deploy/v3/athena-update.sh rollback     put back the newest backup
#   sudo bash deploy/v3/athena-update.sh rollback DIR a specific backup
#
# Where the page lives: SC_AVATAR_DIR if sc-avatar.service sets it, else sc/avatar/web inside the
# sentient-core package in /opt/sc/venv. Files are copied over it; files that only exist on the Orin
# (a .vrma you dropped into moves/, say) are kept.
set -euo pipefail
export LC_ALL=C

PREFIX=${SC_PREFIX:-/opt/sc}
VENV=$PREFIX/venv
BACKUPS=${SC_ATHENA_BACKUPS:-/mnt/orin-ai/backups/athena-update}
URL=${SC_ATHENA_URL:-http://127.0.0.1:8780}
REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
SRC=$REPO/sc/avatar/web

DRY=0; CMD=update; ARG=""
for a in "$@"; do
  case "$a" in
    --dry-run) DRY=1 ;;
    update|rollback) CMD=$a ;;
    -h|--help) sed -n '2,13p' "$0"; exit 0 ;;
    /*) ARG=$a ;;
    *) echo "unknown argument: $a (try --help)" >&2; exit 2 ;;
  esac
done

say()  { printf '\033[1m[athena-update]\033[0m %s\n' "$*"; }
die()  { printf '\033[31m[athena-update] ERROR:\033[0m %s\n' "$*" >&2; exit 1; }
run()  { if (( DRY )); then printf '  would run: %s\n' "$*"; else "$@"; fi; }

[[ $EUID -eq 0 ]] || die "run with sudo"
[[ -x $VENV/bin/python ]] || die "$VENV not found: this isn't a v3 Orin"
systemctl cat sc-avatar.service >/dev/null 2>&1 || die "sc-avatar.service isn't installed (deploy/v3/install.sh --avatar)"
[[ -f $SRC/index.html && -d $SRC/moves ]] || die "$SRC is not the ATHENA page (run this from a sentient-core checkout)"

target_dir() {
  local env dir
  env=$(systemctl show -p Environment --value sc-avatar.service 2>/dev/null || true)
  dir=$(tr ' ' '\n' <<<"$env" | sed -n 's/^SC_AVATAR_DIR=//p' | tail -n 1)
  if [[ -z $dir ]]; then
    dir=$(cd / && "$VENV/bin/python" -I -c 'import importlib.util, pathlib
spec = importlib.util.find_spec("sc.avatar")
print(pathlib.Path(spec.origin).parent / "web" if spec and spec.origin else "")')
  fi
  [[ -n $dir && -f $dir/index.html ]] || die "can't find the page sc-avatar serves (got '${dir:-nothing}')"
  readlink -f "$dir"
}

served_sha() {  # sha256 of a file as sc-avatar serves it now
  (cd / && "$VENV/bin/python" -I - "$URL/$1" <<'PY'
import hashlib, sys, urllib.request
with urllib.request.urlopen(sys.argv[1], timeout=10) as r:
    print(hashlib.sha256(r.read()).hexdigest())
PY
  ) 2>/dev/null || true
}

wait_up() {
  local _
  for _ in $(seq 1 30); do
    [[ -n $(served_sha "") ]] && return 0
    sleep 1
  done
  return 1
}

WEB=$(target_dir)
PKG=""  # the installed sc/avatar package, when the page is the one inside it
[[ $(basename "$WEB") == web && -f $(dirname "$WEB")/server.py ]] && PKG=$(dirname "$WEB")
[[ $(readlink -f "$SRC") != "$WEB" ]] || die "sc-avatar already serves this checkout ($WEB): nothing to copy, just restart sc-avatar"

if [[ $CMD == rollback ]]; then
  from=${ARG:-$(find "$BACKUPS" -mindepth 1 -maxdepth 1 -type d 2>/dev/null | sort | tail -n 1)}
  from=${from%/}
  [[ -n $from && -d $from/web ]] || die "no backup found in $BACKUPS"
  say "putting back $from/web over $WEB"
  run cp -a "$from/web/." "$WEB/"
  [[ -n $PKG && -d $from/py ]] && run cp -a "$from/py/." "$PKG/"
  run systemctl restart sc-avatar.service
  (( DRY )) || { wait_up || die "sc-avatar didn't come back: journalctl -u sc-avatar -n 50"; }
  say "done; reload ATHENA in the browser (Ctrl+Shift+R)"
  exit 0
fi

STAMP=$(date +%Y%m%d-%H%M%S)
say "page served from: $WEB"
say "new page from:    $SRC ($(git -C "$REPO" rev-parse --short HEAD 2>/dev/null || echo 'no git'))"
changed=$( (cd "$SRC" && find . -type f ! -name '.*' -print0 | while IFS= read -r -d '' f; do
  cmp -s "$f" "$WEB/$f" || echo "web/${f#./}"
done)
if [[ -n $PKG ]]; then for f in "$REPO"/sc/avatar/*.py; do
  cmp -s "$f" "$PKG/${f##*/}" || echo "${f##*/}"
done; fi)
if [[ -z $changed ]]; then
  say "nothing has changed: the Orin already has this page"
  exit 0
fi
say "files to update: $(wc -l <<<"$changed")"
while IFS= read -r f; do echo "    $f"; done <<<"$changed"

run mkdir -p "$BACKUPS/$STAMP"
run cp -a "$WEB" "$BACKUPS/$STAMP/web"
if [[ -n $PKG ]]; then
  run mkdir -p "$BACKUPS/$STAMP/py"
  run cp -a "$PKG"/*.py "$BACKUPS/$STAMP/py/"
fi
(( DRY )) || say "backup: $BACKUPS/$STAMP/web"
run cp -r --no-preserve=mode,ownership "$SRC/." "$WEB/"
run chmod -R a+rX "$WEB"
if [[ -n $PKG ]]; then
  run cp --no-preserve=mode,ownership "$REPO"/sc/avatar/*.py "$PKG/"
  run chmod a+r "$PKG"/*.py
fi
run systemctl restart sc-avatar.service
if (( DRY )); then say "dry run: nothing changed"; exit 0; fi

wait_up || { say "sc-avatar didn't come back; putting the backup back"; cp -a "$BACKUPS/$STAMP/web/." "$WEB/"
  [[ -n $PKG ]] && cp -a "$BACKUPS/$STAMP/py/." "$PKG/"
  systemctl restart sc-avatar.service; die "update rolled back: journalctl -u sc-avatar -n 50"; }
want=$(sha256sum "$SRC/moves/jump.vrma" | cut -d' ' -f1)
got=$(served_sha moves/jump.vrma)
[[ $got == "$want" ]] || die "sc-avatar is up but serves a different jump.vrma (rollback: sudo bash $0 rollback)"
say "sc-avatar serves the new moves. Reload ATHENA once with Ctrl+Shift+R (the old moves may be cached)."
say "undo: sudo bash deploy/v3/athena-update.sh rollback"
