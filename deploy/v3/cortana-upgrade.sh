#!/usr/bin/env bash
# cortana-upgrade.sh: put Cortana's mind upgrade (facts, her own notes, decide, heartbeat, and since
# 16 Dec learning: lessons from corrections, a diary of past talks, a nightly tidy) on the Orin, with a
# backup first and an automatic rollback if sc-core doesn't come back healthy. It also takes the
# acceptance-test lines (fake dog "Biscuit", "teal", ...) out of her memory, after its own backup.
#
#   sudo bash deploy/v3/cortana-upgrade.sh              back up, install, tidy old services, health check
#   sudo bash deploy/v3/cortana-upgrade.sh --dry-run    say what it would do, change nothing
#   sudo bash deploy/v3/cortana-upgrade.sh status       what's installed, the mind's state, RAM
#   sudo bash deploy/v3/cortana-upgrade.sh rollback     put back the newest backup (code, personality,
#                                                       old services, model); --with-db also the database
#   sudo bash deploy/v3/cortana-upgrade.sh rollback DIR a specific backup
#
# Options for install: --no-cleanup (leave old services alone), --keep-model (don't switch to Qwen3 4B),
#   --keep-test-data (leave the acceptance-test lines in her memory).
#
# What it touches, and nothing else:
#   * the sentient-core package in /opt/sc/venv (pip --no-deps: no new libraries), and
#     /opt/sc/personality/heartbeat.md (new). cortana.md is copied only if it differs.
#   * sc-core.service: stopped, the test lines removed from the database (tools/sc_mind_clean.py,
#     which backs the database up first), started again. sc-llm is restarted only if the default model changes
#     (through sc-model, which tests the model and puts the old one back on failure).
#   * the old stack's units and Gods Eye / T3MP3ST (units or containers), if still running:
#     stopped and disabled, NOT deleted. Rollback starts exactly the ones it stopped.
# The database gets new tables only (schema version unchanged), so the old code still opens it and
# rollback doesn't need to restore it; rollback --with-db also puts the test lines back.
# RAM: no new model and no new service; one model stays loaded at a time.
set -euo pipefail
export LC_ALL=C

PREFIX=${SC_PREFIX:-/opt/sc}
VENV=$PREFIX/venv
DB=${SC_DB:-/var/lib/sc/sc.db}
ETC=${SC_ETC:-/etc/sc}
BACKUPS=${SC_UPGRADE_BACKUPS:-/mnt/orin-ai/backups/cortana-upgrade}
HEALTH=${SC_HEALTH_URL:-}   # default: worked out from sc.toml (port, http or https)
HEALTH_WAIT=${SC_HEALTH_WAIT_S:-180}
EXPECT_HOST=nano-desktop
DEFAULT_MODEL=huihui-qwen3-4b
REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
# The previous build's units (same list as tools/nanob_cutover.sh OLD_UNITS).
OLD_UNITS=(orin-watchdog.timer orin-watchdog.service orin-kiosk.service orin-dashboard.service
           orin-voice.service orin-oracle.service orin-core.service orin-llm.service
           coretana-console.service ollama.service voice-companion.service)
# Gods Eye and T3MP3ST move to the ATHENA PC (Jack, 15 Dec): matched by name.
PAUSE_RE='gods.?eye|tempest|t3mp3st'

DRY=0; CLEANUP=1; KEEP_MODEL=0; WITH_DB=0; CLEAN_DB=1; CMD=install; ARG=""
# A backup that already has this file was taken after this upgrade went in (rollback skips those).
MARK=learn.py
for a in "$@"; do
  case "$a" in
    --dry-run) DRY=1 ;;
    --no-cleanup) CLEANUP=0 ;;
    --keep-model) KEEP_MODEL=1 ;;
    --keep-test-data) CLEAN_DB=0 ;;
    --with-db) WITH_DB=1 ;;
    install|status|rollback) CMD=$a ;;
    -h|--help) sed -n '2,30p' "$0"; exit 0 ;;
    /*) ARG=$a ;;
    *) echo "unknown argument: $a (try --help)" >&2; exit 2 ;;
  esac
done

say()  { printf '\033[1m[cortana-upgrade]\033[0m %s\n' "$*"; }
warn() { printf '\033[33m[cortana-upgrade] WARNING:\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[31m[cortana-upgrade] ERROR:\033[0m %s\n' "$*" >&2; exit 1; }
run()  { if (( DRY )); then printf '  would run: %s\n' "$*"; else "$@"; fi; }

[[ $EUID -eq 0 ]] || die "run with sudo"
[[ -x $VENV/bin/python ]] || die "$VENV not found: this isn't a v3 Orin (deploy/v3/install.sh first)"

pkg_dir() { (cd / && "$VENV/bin/python" -I - <<'PY'
import importlib.util, pathlib
spec = importlib.util.find_spec("sc")
print(pathlib.Path(spec.origin).parent if spec and spec.origin else "")
PY
); }
dist_dirs() { local site; site=$(dirname "$(pkg_dir)"); ls -d "$site"/sentient_core-*.dist-info 2>/dev/null || true; }
mem_line() { free -m | awk '/^Mem:/ {printf "RAM used %s MB of %s MB, available %s MB", $3, $2, $7}'; }

health_url() {  # loopback, sc.toml's port, https when sc.toml sets a certificate
  [[ -n "$HEALTH" ]] && { echo "$HEALTH"; return; }
  (cd / && SC_CONFIG="$ETC/sc.toml" "$VENV/bin/python" -I -c 'from sc.config import load_settings
s = load_settings()
print(("https" if s.tls_cert else "http") + f"://127.0.0.1:{s.bind_port}/healthz")' 2>/dev/null) \
    || echo "http://127.0.0.1:8770/healthz"
}
get_health() {  # full /healthz body (a token from the token file gets the full answer on a LAN bind)
  local tok=""
  [[ -r "$ETC/tokens" ]] && tok=$(awk '!/^[[:space:]]*(#|$)/ && $2 ~ /chat/ {print $3; exit}' "$ETC/tokens")
  if [[ -n "$tok" ]]; then
    curl -sk --max-time 10 -H @- "$(health_url)" <<<"Authorization: Bearer $tok" || true
  else
    curl -sk --max-time 10 "$(health_url)" || true
  fi
}
health_is() {  # health_is mind|db|ok <<< body : does the answer show it?
  "$VENV/bin/python" -I -c 'import json, sys
try:
    h = json.loads(sys.stdin.read() or "{}")
except ValueError:
    sys.exit(1)
want = sys.argv[1]
ok = {"mind": "mind" in h and h.get("db") == "ok", "db": h.get("db") == "ok", "ok": h.get("status") == "ok"}[want]
sys.exit(0 if ok else 1)' "$1"
}
healthy() {  # wait up to $1 s for sc-core to answer with the mind running and the database ok.
  # The model still loading ("degraded" llm) is reported but is not a reason to undo the upgrade.
  local deadline=$(( SECONDS + $1 )) body=""
  while (( SECONDS < deadline )); do
    body=$(get_health)
    if health_is mind <<<"$body"; then
      health_is ok <<<"$body" || warn "sc-core is up with the mind, but the model isn't answering yet (sc-model / journalctl -u sc-llm)"
      return 0
    fi
    sleep 3
  done
  echo "  last answer: ${body:0:300}"
  return 1
}

restart_core() {
  run systemctl restart sc-core.service
}

# ── status ──────────────────────────────────────────────────────────────
if [[ $CMD == status ]]; then
  say "source: $(cat "$VENV/.sc-source" 2>/dev/null || echo unknown); package: $(pkg_dir)"
  if [[ -f "$(pkg_dir)/mind.py" ]]; then say "mind code: installed"; else say "mind code: NOT installed"; fi
  if [[ -f "$(pkg_dir)/$MARK" ]]; then say "learning code: installed"; else say "learning code: NOT installed"; fi
  say "sc-core: $(systemctl is-active sc-core.service 2>/dev/null || true); model: $(sc-model current 2>/dev/null || echo unknown)"
  get_health | "$VENV/bin/python" -c 'import json,sys
try:
    h = json.load(sys.stdin)
except ValueError:
    sys.exit("  /healthz: no answer")
print("  health:", h.get("status"), "| memory:", h.get("memory"), "| mind:", h.get("mind", "not running"))' || true
  say "$(mem_line)"
  ls -1d "$BACKUPS"/*/ 2>/dev/null | tail -3 | sed 's/^/  backup: /' || true
  exit 0
fi

# ── rollback ────────────────────────────────────────────────────────────
rollback() {
  local dir=$1
  [[ -d "$dir" && -f "$dir/manifest" ]] || die "no backup at $dir"
  say "rolling back from $dir"
  local pkg site
  pkg=$(pkg_dir); site=$(dirname "$pkg")
  [[ -d "$dir/code/sc" ]] || die "$dir/code/sc missing"
  run systemctl stop sc-core.service
  run rm -rf "$pkg"
  for d in $(dist_dirs); do run rm -rf "$d"; done
  run cp -a "$dir/code/sc" "$site/"
  for d in "$dir"/code/sentient_core-*.dist-info; do [[ -d "$d" ]] && run cp -a "$d" "$site/"; done
  [[ -f "$dir/sc-source" ]] && run cp "$dir/sc-source" "$VENV/.sc-source"
  if [[ -d "$dir/personality" ]]; then
    run rm -f "$PREFIX/personality/heartbeat.md"
    run cp -a "$dir/personality/." "$PREFIX/personality/"
  fi
  if (( WITH_DB )); then
    [[ -f "$dir/sc.db" ]] || die "$dir/sc.db missing"
    say "restoring the database too (conversations since the backup are lost)"
    run cp "$DB" "$dir/sc.db.replaced-$(date +%s)" 2>/dev/null || true
    run rm -f "$DB-wal" "$DB-shm"
    run install -m 0600 -o sc -g sc "$dir/sc.db" "$DB"
  fi
  # Old services this run stopped: put each back as it was.
  if [[ -f "$dir/stopped-units" ]]; then
    while read -r unit enabled active; do
      [[ -n "$unit" ]] || continue
      [[ "$enabled" == enabled ]] && { run systemctl enable "$unit" || true; }
      [[ "$active" == active ]] && { run systemctl start "$unit" || true; }
      say "  restored $unit ($enabled, $active)"
    done < "$dir/stopped-units"
  fi
  if [[ -f "$dir/stopped-containers" ]] && command -v docker >/dev/null; then
    while read -r name policy; do
      [[ -n "$name" ]] || continue
      run docker update --restart="$policy" "$name" || true
      run docker start "$name" || true
      say "  restored container $name (restart=$policy)"
    done < "$dir/stopped-containers"
  fi
  if [[ -f "$dir/model" ]]; then
    local old; old=$(cat "$dir/model")
    if [[ -n "$old" && "$old" != "$(sc-model current 2>/dev/null || true)" ]]; then
      say "  putting the model back to $old"
      run sc-model use "$old" || warn "sc-model use $old failed: check 'sc-model'"
    fi
  fi
  run systemctl start sc-core.service
  if (( DRY )); then say "dry run: nothing was changed"; return 0; fi
  say "waiting for sc-core"
  for _ in $(seq 1 60); do
    get_health | health_is db && break
    sleep 3
  done
  get_health; echo
  say "rollback done. $(mem_line)"
}

if [[ $CMD == rollback ]]; then
  dir=$ARG
  if [[ -z "$dir" ]]; then  # the newest backup taken BEFORE the upgrade (run twice, the newest has it)
    for d in $(ls -1d "$BACKUPS"/*/ 2>/dev/null | sort -r); do
      [[ -f "$d/code/sc/$MARK" ]] && continue
      dir=$d; break
    done
    dir=${dir:-$(ls -1d "$BACKUPS"/*/ 2>/dev/null | tail -1)}
  fi
  [[ -n "$dir" ]] || die "no backups in $BACKUPS"
  rollback "${dir%/}"
  exit 0
fi

# ── install ─────────────────────────────────────────────────────────────
[[ -f "$REPO/sc/mind.py" && -f "$REPO/sc/$MARK" && -f "$REPO/tools/sc_mind_clean.py" ]] \
  || die "$REPO doesn't have the upgrade (git checkout the branch first)"
host=$(hostname)
[[ "$host" == "$EXPECT_HOST" ]] || warn "hostname is $host, expected $EXPECT_HOST: carrying on"
systemctl cat sc-core.service >/dev/null 2>&1 || die "sc-core.service isn't installed"
avail=$(df -Pm "$(dirname "$BACKUPS")" 2>/dev/null | awk 'NR==2 {print $4}')
[[ -z "$avail" || "$avail" -gt 300 ]] || die "less than 300 MB free under $(dirname "$BACKUPS")"
SRC_ID=$(git -C "$REPO" rev-parse --short HEAD 2>/dev/null || echo unknown)
say "upgrade from $REPO ($SRC_ID) — $(mem_line)"
(( DRY )) && say "dry run: nothing below is executed"

# 1. backup
STAMP=$(date +%Y%m%d-%H%M%S)
BK=$BACKUPS/$STAMP
PKG=$(pkg_dir)
[[ -n "$PKG" && -d "$PKG" ]] || die "can't find the installed sc package"
say "1/7 backup -> $BK"
run install -d -m 0700 "$BK/code" "$BK/personality"
run cp -a "$PKG" "$BK/code/"
for d in $(dist_dirs); do run cp -a "$d" "$BK/code/"; done
[[ -f "$VENV/.sc-source" ]] && run cp "$VENV/.sc-source" "$BK/sc-source"
run cp -a "$PREFIX/personality/." "$BK/personality/"
[[ -f "$ETC/sc.toml" ]] && run cp -a "$ETC/sc.toml" "$BK/sc.toml"
if [[ -f "$DB" ]]; then
  if (( DRY )); then echo "  would copy $DB (online backup, integrity-checked)"; else
    "$VENV/bin/python" - "$DB" "$BK/sc.db" <<'PY'
import sqlite3, sys
src, dst = sqlite3.connect(sys.argv[1]), sqlite3.connect(sys.argv[2])
src.backup(dst)
ok = dst.execute("PRAGMA integrity_check").fetchone()[0]
dst.close(); src.close()
sys.exit(0 if ok == "ok" else f"backup integrity_check: {ok}")
PY
    chmod 0600 "$BK/sc.db"
  fi
fi
if command -v sc-model >/dev/null; then
  (( DRY )) || sc-model current > "$BK/model" 2>/dev/null || true
fi
(( DRY )) || : > "$BK/stopped-units"
(( DRY )) || : > "$BK/stopped-containers"
(( DRY )) || printf 'stamp=%s\nfrom=%s\nto=%s\n' "$STAMP" "$(cat "$VENV/.sc-source" 2>/dev/null || echo unknown)" "$SRC_ID" > "$BK/manifest"

fail() {  # anything after the backup that goes wrong: roll back and stop
  warn "$1"
  if (( DRY )); then exit 1; fi
  warn "rolling back automatically"
  rollback "$BK" || warn "rollback hit a problem: see above, backup is in $BK"
  journalctl -u sc-core -n 40 --no-pager 2>/dev/null | tail -40 || true
  exit 1
}

# 2. code
say "2/7 install the new sc package (no new dependencies)"
if ! run "$VENV/bin/pip" install --no-deps --no-input -q "$REPO"; then
  run "$VENV/bin/pip" install --no-deps --no-input --no-build-isolation -q "$REPO" || fail "pip install failed"
fi
(( DRY )) || echo "$(git -C "$REPO" rev-parse HEAD 2>/dev/null || echo unknown)" > "$VENV/.sc-source"
(cd / && run "$VENV/bin/python" -I -c "import sc.core, sc.api, sc.mind, sc.agency, sc.facts, sc.learn") || fail "the new code doesn't import"
run install -m 0644 "$REPO/personality/heartbeat.md" "$PREFIX/personality/heartbeat.md"
if ! cmp -s "$REPO/personality/cortana.md" "$PREFIX/personality/cortana.md"; then
  run install -m 0644 "$REPO/personality/cortana.md" "$PREFIX/personality/cortana.md"
  say "  cortana.md updated from the repo"
fi
# Config check with the new settings, before the restart.
(cd / && run env SC_CONFIG="$ETC/sc.toml" "$VENV/bin/python" -c "from sc.config import load_settings; s = load_settings(); \
print('  mind', s.mind, '| learn', s.learn, '| decide', s.decide, '| heartbeat', s.heartbeat, s.heartbeat_active_hours)") \
  || fail "sc.toml doesn't load with the new code"

# 3. old services (reversible: stop + disable, recorded for rollback)
if (( CLEANUP )); then
  say "3/7 tidy old services (stopped and disabled, not deleted)"
  mapfile -t paused < <(systemctl list-unit-files --type=service --type=timer --no-legend 2>/dev/null \
                        | awk '{print $1}' | grep -Ei "$PAUSE_RE" || true)
  for unit in "${OLD_UNITS[@]}" "${paused[@]}"; do
    [[ -n "$unit" ]] || continue
    systemctl cat "$unit" >/dev/null 2>&1 || continue
    en=$(systemctl is-enabled "$unit" 2>/dev/null || true)
    ac=$(systemctl is-active "$unit" 2>/dev/null || true)
    [[ "$en" == enabled || "$ac" == active ]] || continue
    (( DRY )) || echo "$unit $en $ac" >> "$BK/stopped-units"
    run systemctl disable --now "$unit" || warn "couldn't stop $unit"
    say "  stopped $unit (was $en, $ac)"
  done
  if command -v docker >/dev/null && docker info >/dev/null 2>&1; then
    while read -r name; do
      [[ -n "$name" ]] || continue
      policy=$(docker inspect -f '{{.HostConfig.RestartPolicy.Name}}' "$name" 2>/dev/null || echo no)
      (( DRY )) || echo "$name ${policy:-no}" >> "$BK/stopped-containers"
      run docker update --restart=no "$name"
      run docker stop "$name"
      say "  stopped container $name (restart was ${policy:-no})"
    done < <(docker ps --format '{{.Names}}' | grep -Ei "$PAUSE_RE" || true)
  fi
  for port in 5173 3333; do
    pid=$(ss -ltnpH "sport = :$port" 2>/dev/null | grep -o 'pid=[0-9]*' | head -1 | cut -d= -f2 || true)
    [[ -n "$pid" ]] && warn "something still listens on :$port (pid $pid, $(ps -o comm= -p "$pid" 2>/dev/null)): not a unit or container I recognise, left alone"
  done
else
  say "3/7 old services: skipped (--no-cleanup)"
fi

# 4. default model: Qwen3 4B Instruct (one model loaded at a time; sc-model rolls itself back)
if (( ! KEEP_MODEL )) && command -v sc-model >/dev/null; then
  cur=$(sc-model current 2>/dev/null || true)
  if [[ "$cur" == "$DEFAULT_MODEL" ]]; then
    say "4/7 model: $DEFAULT_MODEL already loaded"
  elif sc-model 2>/dev/null | grep -q "$DEFAULT_MODEL" && ! sc-model 2>/dev/null | grep "$DEFAULT_MODEL" | grep -q MISSING; then
    say "4/7 model: switching $cur -> $DEFAULT_MODEL"
    run sc-model use "$DEFAULT_MODEL" || warn "sc-model kept $cur (it tests the new model and puts the old one back)"
  else
    warn "4/7 model: $DEFAULT_MODEL isn't in /etc/sc/models.conf or its file is missing; keeping $cur"
  fi
else
  say "4/7 model: left as it is"
fi

# 5. take the acceptance-test lines out of her memory (sc-core must be stopped: it keeps the index in RAM)
CLEAN=(env -C "$REPO" "$VENV/bin/python" -I tools/sc_mind_clean.py --db "$DB")
if (( CLEAN_DB )) && [[ -f "$DB" ]]; then
  say "5/7 test lines in her memory (fake dog Biscuit, teal, ...)"
  if (( DRY )); then
    "${CLEAN[@]}" || warn "couldn't read the database to list them"
    echo "  would stop sc-core, back the database up to $BK/sc-before-clean.db and remove the lines above"
  else
    systemctl stop sc-core.service
    "${CLEAN[@]}" --apply --backup "$BK/sc-before-clean.db" || fail "removing the test lines failed"
  fi
else
  say "5/7 test lines: left alone"
fi

# 6. restart only sc-core
say "6/7 restart sc-core"
restart_core

# 6. health
if (( DRY )); then say "7/7 health check: skipped in a dry run"; say "dry run done: nothing was changed"; exit 0; fi
say "7/7 health check (up to 3 minutes; the model may be loading)"
healthy "$HEALTH_WAIT" || fail "sc-core didn't report healthy with the mind running"
since=$(date -d '-4 min' '+%Y-%m-%d %H:%M:%S')
if journalctl -u sc-core --since "$since" --no-pager 2>/dev/null | grep -q Traceback; then
  journalctl -u sc-core --since "$since" --no-pager | grep -A8 Traceback | head -30
  fail "sc-core logged a traceback after the restart"
fi
journalctl -u sc-core --since "$since" --no-pager 2>/dev/null | grep -m1 "mind on" | sed 's/^/  /' || true
get_health | "$VENV/bin/python" -c 'import json,sys; h=json.load(sys.stdin); print("  health:", h["status"], "| llm:", h["llm"].get("status"), "| memory:", h["memory"], "| mind:", h["mind"])'
say "done. $(mem_line)"
say "backup: $BK   undo: sudo bash $REPO/deploy/v3/cortana-upgrade.sh rollback"
