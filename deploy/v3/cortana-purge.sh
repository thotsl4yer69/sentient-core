#!/usr/bin/env bash
# cortana-purge.sh: wipe the made-up test facts (Biscuit the kelpie, teal, ...) from every place Cortana
# keeps them, and stop her reciting facts in greetings. Backup first; automatic rollback if sc-core
# doesn't come back healthy or the check still finds a test fact.
#
#   sudo bash deploy/v3/cortana-purge.sh              back up, install, purge, restart, check
#   sudo bash deploy/v3/cortana-purge.sh --dry-run    list what would go, change nothing
#   sudo bash deploy/v3/cortana-purge.sh check        prove it: every store, exit 0 only when clean
#   sudo bash deploy/v3/cortana-purge.sh rollback     put back the newest backup (code, database, voice.toml)
#   sudo bash deploy/v3/cortana-purge.sh rollback DIR a specific backup
#
# What changes:
#   * sc.db: test facts out of the chat log, raw memories, facts, her notes, lessons and diary
#     (tools/sc_mind_purge.py); open sessions closed so nothing old is replayed.
#   * /etc/sc/voice.toml: "Biscuit" out of the speech-to-text hint.
#   * the sc package in /opt/sc/venv (pip --no-deps): greetings get no facts, the full "what you know
#     about Jack" list only when he asks about himself, ATHENA's New chat really starts fresh.
#   * sc-core restarted; sc-avatar and sc-voice restarted only if running.
# Her personality file is not touched.
set -euo pipefail
export LC_ALL=C

PREFIX=${SC_PREFIX:-/opt/sc}
VENV=$PREFIX/venv
DB=${SC_DB:-/var/lib/sc/sc.db}
ETC=${SC_ETC:-/etc/sc}
BACKUPS=${SC_PURGE_BACKUPS:-/mnt/orin-ai/backups/cortana-purge}
HEALTH_WAIT=${SC_HEALTH_WAIT_S:-180}
REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
TOOL=(env -C "$REPO" "$VENV/bin/python" -I tools/sc_mind_purge.py --db "$DB" --voice-toml "$ETC/voice.toml"
      --personality "$PREFIX/personality")

DRY=0; CMD=install; ARG=""
for a in "$@"; do
  case "$a" in
    --dry-run) DRY=1 ;;
    install|check|rollback) CMD=$a ;;
    -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
    /*) ARG=$a ;;
    *) echo "unknown argument: $a (try --help)" >&2; exit 2 ;;
  esac
done

say()  { printf '\033[1m[cortana-purge]\033[0m %s\n' "$*"; }
warn() { printf '\033[33m[cortana-purge] WARNING:\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[31m[cortana-purge] ERROR:\033[0m %s\n' "$*" >&2; exit 1; }
run()  { if (( DRY )); then printf '  would run: %s\n' "$*"; else "$@"; fi; }

[[ $EUID -eq 0 ]] || die "run with sudo"
[[ -x $VENV/bin/python ]] || die "$VENV not found: this isn't a v3 Orin"
[[ -f "$REPO/tools/sc_mind_purge.py" ]] || die "$REPO doesn't have the purge tool (git pull the branch first)"
[[ -f "$DB" ]] || die "no database at $DB"

pkg_dir() { (cd / && "$VENV/bin/python" -I - <<'PY'
import importlib.util, pathlib
spec = importlib.util.find_spec("sc")
print(pathlib.Path(spec.origin).parent if spec and spec.origin else "")
PY
); }
dist_dirs() { local site; site=$(dirname "$(pkg_dir)"); ls -d "$site"/sentient_core-*.dist-info 2>/dev/null || true; }
health_url() {
  (cd / && SC_CONFIG="$ETC/sc.toml" "$VENV/bin/python" -I -c 'from sc.config import load_settings
s = load_settings()
print(("https" if s.tls_cert else "http") + f"://127.0.0.1:{s.bind_port}/healthz")' 2>/dev/null) \
    || echo "http://127.0.0.1:8770/healthz"
}
db_ok() {  # sc-core answers and its database is ok
  local tok="" body
  [[ -r "$ETC/tokens" ]] && tok=$(awk '!/^[[:space:]]*(#|$)/ && $2 ~ /chat/ {print $3; exit}' "$ETC/tokens")
  if [[ -n "$tok" ]]; then body=$(curl -sk --max-time 10 -H @- "$(health_url)" <<<"Authorization: Bearer $tok" || true)
  else body=$(curl -sk --max-time 10 "$(health_url)" || true); fi
  "$VENV/bin/python" -I -c 'import json,sys
try: sys.exit(0 if json.loads(sys.argv[1] or "{}").get("db") == "ok" else 1)
except ValueError: sys.exit(1)' "$body"
}
restart_extras() {
  for u in sc-avatar.service sc-voice.service; do
    if systemctl is-active -q "$u" 2>/dev/null; then run systemctl restart "$u" || warn "couldn't restart $u"; fi
  done
}

# ── check ───────────────────────────────────────────────────────────────
if [[ $CMD == check ]]; then
  "${TOOL[@]}" --check
  exit $?
fi

# ── rollback ────────────────────────────────────────────────────────────
rollback() {
  local dir=$1 pkg site
  [[ -d "$dir" && -f "$dir/manifest" && -d "$dir/code/sc" ]] || die "no complete backup at $dir"
  # a run stopped before the purge step has no database copy: the database was never touched then
  say "rolling back from $dir"
  pkg=$(pkg_dir); site=$(dirname "$pkg")
  run systemctl stop sc-core.service
  run rm -rf "$pkg"
  for d in $(dist_dirs); do run rm -rf "$d"; done
  run cp -a "$dir/code/sc" "$site/"
  for d in "$dir"/code/sentient_core-*.dist-info; do [[ -d "$d" ]] && run cp -a "$d" "$site/"; done
  [[ -f "$dir/sc-source" ]] && run cp "$dir/sc-source" "$VENV/.sc-source"
  if [[ -f "$dir/sc.db" ]]; then
    run rm -f "$DB-wal" "$DB-shm"
    run install -m 0600 -o sc -g sc "$dir/sc.db" "$DB"
  else
    warn "no database copy in $dir: the purge hadn't run, so the database is left as it is"
  fi
  [[ -f "$dir/voice.toml" ]] && run install -m 0640 -o root -g sc "$dir/voice.toml" "$ETC/voice.toml"
  run systemctl start sc-core.service
  restart_extras
  say "rolled back"
}

if [[ $CMD == rollback ]]; then
  dir=${ARG:-$(ls -1d "$BACKUPS"/*/ 2>/dev/null | tail -1)}
  [[ -n "$dir" ]] || die "no backups in $BACKUPS"
  rollback "${dir%/}"
  exit 0
fi

# ── install ─────────────────────────────────────────────────────────────
# Run on its own when started by hand: a dropped SSH session can't stop it halfway. cortana-everything.sh
# runs this as one of its steps and sets SC_PURGE_FROM_DEPLOY=1, so that run stays in charge.
deploy_running() {  # a cortana-everything.sh install or rollback (not a check or dry run) is going
  pgrep -fa 'cortana-everything\.sh' 2>/dev/null | grep -v -e ' check' -e '--dry-run' | grep -q .
}
if (( ! DRY )) && [[ ${SC_PURGE_FROM_DEPLOY:-0} != 1 && -z ${SC_PURGE_DETACHED:-} ]]; then
  install -d -m 0700 "$BACKUPS"
  LOG=$BACKUPS/$CMD-$(date +%Y%m%d-%H%M%S).log
  SC_PURGE_DETACHED=1 setsid nohup bash "$0" "$@" > "$LOG" 2>&1 < /dev/null &
  pid=$!
  ln -sfn "$LOG" "$BACKUPS/latest.log"
  say "running on its own now, so a dropped connection won't stop it; log: $LOG"
  say "if you get cut off, see where it's up to with: tail -f $BACKUPS/latest.log"
  tail --pid="$pid" -n +1 -f "$LOG" 2>/dev/null || true
  wait "$pid" 2>/dev/null; exit $?
fi
if [[ ${SC_PURGE_FROM_DEPLOY:-0} != 1 ]]; then
  if (( DRY )); then
    deploy_running && warn "cortana-everything.sh is still running: the real purge will wait for it to finish"
  else
    waited=0
    while deploy_running; do
      (( waited % 60 == 0 )) && say "cortana-everything.sh is still running; waiting for it to finish (${waited}s so far)"
      (( waited >= ${SC_PURGE_WAIT_S:-5400} )) && die "cortana-everything.sh is still running after ${waited}s; nothing changed. Run this again once it ends."
      sleep 10; waited=$(( waited + 10 ))
    done
    (( waited )) && say "cortana-everything.sh has finished; going ahead"
  fi
fi

SRC_ID=$(git -C "$REPO" rev-parse --short HEAD 2>/dev/null || echo unknown)
say "purge from $REPO ($SRC_ID)"
if (( DRY )); then
  say "dry run: nothing below is executed"
  "${TOOL[@]}"
  echo "  would back up code, database and voice.toml to $BACKUPS/<time>, stop sc-core, install the code,"
  echo "  remove the rows above, start sc-core, restart sc-avatar/sc-voice if running, then run the check"
  exit 0
fi

STAMP=$(date +%Y%m%d-%H%M%S)
BK=$BACKUPS/$STAMP
PKG=$(pkg_dir)
[[ -n "$PKG" && -d "$PKG" ]] || die "can't find the installed sc package"
say "1/5 backup -> $BK"
install -d -m 0700 "$BK/code"
cp -a "$PKG" "$BK/code/"
for d in $(dist_dirs); do cp -a "$d" "$BK/code/"; done
[[ -f "$VENV/.sc-source" ]] && cp "$VENV/.sc-source" "$BK/sc-source"
[[ -f "$ETC/voice.toml" ]] && cp -a "$ETC/voice.toml" "$BK/voice.toml"
printf 'stamp=%s\nfrom=%s\nto=%s\n' "$STAMP" "$(cat "$VENV/.sc-source" 2>/dev/null || echo unknown)" "$SRC_ID" > "$BK/manifest"

fail() {
  warn "$1"
  warn "rolling back automatically"
  rollback "$BK" || warn "rollback hit a problem: backup is in $BK"
  journalctl -u sc-core -n 30 --no-pager 2>/dev/null | tail -30 || true
  exit 1
}

say "2/5 stop sc-core and install the code"
systemctl stop sc-core.service
# the database backup is taken by the purge tool below (online, integrity-checked) into $BK/sc.db
if ! "$VENV/bin/pip" install --no-deps --no-input -q "$REPO"; then
  "$VENV/bin/pip" install --no-deps --no-input --no-build-isolation -q "$REPO" || fail "pip install failed"
fi
git -C "$REPO" rev-parse HEAD > "$VENV/.sc-source" 2>/dev/null || true
(cd / && "$VENV/bin/python" -I -c "import sc.core, sc.api, sc.mind, sc.memory, sc.avatar.server") || fail "the new code doesn't import"

say "3/5 purge the test facts"
"${TOOL[@]}" --apply --backup "$BK/sc.db" || fail "the purge failed"
[[ -f "$BK/sc.db" ]] || fail "no database backup was written"

say "4/5 start sc-core"
systemctl start sc-core.service
restart_extras
ok=0
for _ in $(seq 1 $(( HEALTH_WAIT / 3 ))); do
  if db_ok; then ok=1; break; fi
  sleep 3
done
(( ok )) || fail "sc-core didn't come back healthy"

say "5/5 check every store"
"${TOOL[@]}" --check || fail "test facts are still there"
say "done. backup: $BK   undo: sudo bash $REPO/deploy/v3/cortana-purge.sh rollback"
say "now press New chat on the ATHENA screen and say hello"
