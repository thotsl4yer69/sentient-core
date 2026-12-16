#!/usr/bin/env bash
# cortana-everything.sh: one run that puts all of this branch on the Orin, proves it, and undoes
# itself if it doesn't work.
#
#   sudo bash deploy/v3/cortana-everything.sh --dry-run    say what it would do, change nothing
#   sudo bash deploy/v3/cortana-everything.sh              do it, then print RESULT: PASS or FAIL
#   sudo bash deploy/v3/cortana-everything.sh check        just the final check (exit 0 = PASS)
#   sudo bash deploy/v3/cortana-everything.sh rollback     undo the newest run, all parts
#   sudo bash deploy/v3/cortana-everything.sh rollback DIR undo a specific run
#
# What it does, in order (each part has its own backup inside one run folder):
#   1. Memory purge + new code (deploy/v3/cortana-purge.sh): backs up the sc package, sc.db and
#      voice.toml, installs this checkout into /opt/sc/venv (the harness, the learning upgrade and
#      the avatar server code), wipes the made-up test facts, restarts sc-core and checks it.
#   2. ATHENA page (deploy/v3/athena-update.sh): swappable avatars, one loaded at a time. Skipped
#      with a warning if sc-avatar isn't installed.
#   3. Offline library: a systemd drop-in pointing sc-core at text folders, ZIM files and a running
#      kiwix-serve, whichever exist on the NVMe. Nothing is downloaded, copied or installed. BLACKBOX's
#      vault is never added: the two stay separate.
#      /mnt/orin-ai/library is made as the place to drop your own notes and manuals.
#   4. Eval gate: sc-core stopped, then python -m sc.evals runs every real task the old way and with
#      the new harness against the loaded model; the memory-honesty tasks (say "I don't know" when
#      nothing is saved, recall what is) run 3 times each with the harness and must pass every time.
#      The new harness stays on only if it passes the bar. A memory-honesty miss alone keeps the
#      harness on (the memory gate works either way) and the result says which question missed.
#   5. sc-core started, then the final check: health, harness, purge clean, avatar page, library.
# If parts 1, 2, 3 or 5 fail, everything is rolled back. If only the eval gate fails, the purge
# and avatars stay, the harness is switched off with a drop-in, and the result says FAIL so you know.
# Her personality file is not touched.
#
# Settings (environment): SC_LIBRARY_DIRS="dir1:dir2" adds text folders, SC_KIWIX_URL forces a
# kiwix-serve address, SC_EVERYTHING_SKIP_EVAL=1 skips step 4 (the result then says so).
set -euo pipefail
export LC_ALL=C

PREFIX=${SC_PREFIX:-/opt/sc}
VENV=$PREFIX/venv
DB=${SC_DB:-/var/lib/sc/sc.db}
ETC=${SC_ETC:-/etc/sc}
NVME=${SC_NVME:-/mnt/orin-ai}
LIBRARY=${SC_LIBRARY:-$NVME/library}
BACKUPS=${SC_EVERYTHING_BACKUPS:-$NVME/backups/cortana-everything}
DROPDIR=${SC_DROPIN_DIR:-/etc/systemd/system/sc-core.service.d}
DROP_LIB=$DROPDIR/60-cortana-library.conf
DROP_OFF=$DROPDIR/61-cortana-harness-off.conf
AVATAR_URL=${SC_ATHENA_URL:-http://127.0.0.1:8780}
HEALTH_WAIT=${SC_HEALTH_WAIT_S:-180}
EVAL_TIMEOUT=${SC_EVAL_TIMEOUT_S:-5400}
REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
PURGE=$REPO/deploy/v3/cortana-purge.sh
ATHENA=$REPO/deploy/v3/athena-update.sh

DRY=0; CMD=install; ARG=""
for a in "$@"; do
  case "$a" in
    --dry-run) DRY=1 ;;
    install|check|rollback) CMD=$a ;;
    -h|--help) sed -n '2,32p' "$0"; exit 0 ;;
    /*) ARG=$a ;;
    *) echo "unknown argument: $a (try --help)" >&2; exit 2 ;;
  esac
done

say()  { printf '\033[1m[cortana]\033[0m %s\n' "$*"; }
warn() { printf '\033[33m[cortana] WARNING:\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[31m[cortana] ERROR:\033[0m %s\n' "$*" >&2; exit 1; }

# SC_DEPLOY_TEST=1 is for tests/unit/test_cortana_everything.py, which runs this with stubbed
# systemctl/curl in a temp folder as a normal user.
[[ $EUID -eq 0 || ${SC_DEPLOY_TEST:-0} == 1 ]] || die "run with sudo"
[[ -x $VENV/bin/python ]] || die "$VENV not found: this isn't a v3 Orin"
for f in "$PURGE" "$ATHENA" "$REPO/sc/harness.py" "$REPO/sc/evals.py" "$REPO/tools/sc_mind_purge.py"; do
  [[ -f $f ]] || die "$f is missing: git pull the cortana-learns branch first"
done

avatar_installed() { systemctl cat sc-avatar.service >/dev/null 2>&1; }
llm_url() {
  (cd / && SC_CONFIG="$ETC/sc.toml" "$VENV/bin/python" -I -c 'from sc.config import load_settings
print(load_settings().llm_url)' 2>/dev/null) || echo "http://127.0.0.1:18080"
}
# grep reads a here-string, not a pipe: under pipefail, grep -q quitting early can fail the pipeline
llm_up() { grep -q '"ok"' <<<"$(curl -s --max-time 10 "$(llm_url)/health" || true)"; }

health_json() {  # sc-core's /healthz as JSON (with the chat token, so the full report comes back)
  local url tok=""
  url=$( (cd / && SC_CONFIG="$ETC/sc.toml" "$VENV/bin/python" -I -c 'from sc.config import load_settings
s = load_settings()
print(("https" if s.tls_cert else "http") + f"://127.0.0.1:{s.bind_port}/healthz")' 2>/dev/null) \
        || echo "http://127.0.0.1:8770/healthz")
  [[ -r "$ETC/tokens" ]] && tok=$(awk '!/^[[:space:]]*(#|$)/ && $2 ~ /chat/ {print $3; exit}' "$ETC/tokens")
  if [[ -n $tok ]]; then curl -sk --max-time 10 -H @- "$url" <<<"Authorization: Bearer $tok" || true
  else curl -sk --max-time 10 "$url" || true; fi
}
health_get() {  # health_get KEY.PATH -> value, or empty
  "$VENV/bin/python" -I -c 'import json, sys
try:
    v = json.loads(sys.argv[1] or "{}")
    for k in sys.argv[2].split("."):
        v = v.get(k) if isinstance(v, dict) else None
    print("" if v is None else (json.dumps(v) if isinstance(v, (dict, list)) else v))
except ValueError:
    print("")' "$1" "$2"
}
wait_core() {
  local body
  for _ in $(seq 1 $(( HEALTH_WAIT / 3 ))); do
    body=$(health_json)
    [[ $(health_get "$body" db) == ok ]] && return 0
    sleep 3
  done
  return 1
}

# ── library discovery (read-only) ───────────────────────────────────────
LIB_DIRS=(); LIB_ZIMS=(); LIB_KIWIX=""
is_blackbox() { [[ ${1,,} == *blackbox* ]]; }
discover_library() {
  local d z u
  # BLACKBOX's vault is kept out of Cortana's library (Jack, 16 Dec: "Keep them separate"), so nothing
  # under a blackbox folder is ever added, even through SC_LIBRARY_DIRS or a symlink.
  local -a candidates=("$LIBRARY" "$NVME/knowledge" "$NVME/docs" "$NVME/notes")
  if [[ -n ${SC_LIBRARY_DIRS:-} ]]; then IFS=: read -r -a extra <<<"$SC_LIBRARY_DIRS"; candidates+=("${extra[@]}"); fi
  for d in "${candidates[@]}"; do
    [[ -d $d ]] || continue
    d=$(readlink -f "$d")
    if is_blackbox "$d"; then warn "leaving $d out of Cortana's library (BLACKBOX stays separate)"; continue; fi
    [[ " ${LIB_DIRS[*]} " == *" $d "* ]] || LIB_DIRS+=("$d")
  done
  while IFS= read -r -d '' z; do is_blackbox "$(readlink -f "$z")" || LIB_ZIMS+=("$z"); done \
    < <(find "$NVME" -maxdepth 4 -name '*.zim' -size +1M -print0 2>/dev/null | sort -z)
  if [[ -n ${SC_KIWIX_URL:-} ]]; then LIB_KIWIX=$SC_KIWIX_URL
  else
    for u in http://127.0.0.1:8081 http://127.0.0.1:8090 http://127.0.0.1:8000; do
      if grep -qi 'opds\|<feed' <<<"$(curl -s --max-time 3 "$u/catalog/v2/root.xml" 2>/dev/null || true)"; then LIB_KIWIX=$u; break; fi
    done
  fi
}
has_libzim() { (cd / && "$VENV/bin/python" -I -c 'import libzim' 2>/dev/null); }
join_comma() { local IFS=,; echo "$*"; }
library_dropin() {
  local zims=() z
  # comma separates entries in these settings, so a path with a comma can't be used
  for z in "${LIB_ZIMS[@]}"; do [[ $z == *,* ]] && warn "skipping $z (comma in path)" || zims+=("$z"); done
  has_libzim || zims=()
  printf '# written by deploy/v3/cortana-everything.sh: Cortana offline library\n[Service]\n'
  local dirs=() d
  for d in "${LIB_DIRS[@]}"; do [[ $d == *,* ]] && warn "skipping $d (comma in path)" || dirs+=("$d"); done
  printf 'Environment="SC_KNOWLEDGE_DIRS=%s"\n' "$(join_comma "${dirs[@]}")"
  printf 'Environment="SC_KNOWLEDGE_ZIMS=%s"\n' "$(join_comma "${zims[@]}")"
  printf 'Environment="SC_KIWIX_URL=%s"\n' "$LIB_KIWIX"
}
show_library() {
  say "library folders: ${LIB_DIRS[*]:-none}"
  if (( ${#LIB_ZIMS[@]} )); then
    if has_libzim; then say "ZIM files: ${LIB_ZIMS[*]}"
    else say "ZIM files found but libzim isn't installed, so they're left out: ${LIB_ZIMS[*]}"
         say "  (to use them later: sudo $VENV/bin/pip install libzim, then run this again)"; fi
  else say "ZIM files: none under $NVME"; fi
  say "kiwix-serve: ${LIB_KIWIX:-not running}"
}

# ── final check ─────────────────────────────────────────────────────────
check_all() {  # prints one line per part; returns 0 only when every required part passes
  local body bad=0 v
  body=$(health_json)
  v=$(health_get "$body" db)
  if [[ $v == ok ]]; then echo "  PASS  sc-core answers, database ok (status $(health_get "$body" status))"
  else echo "  FAIL  sc-core health (db=${v:-no answer})"; bad=1; fi
  v=$(health_get "$body" llm.ok)
  [[ $v == True || $v == true ]] && echo "  PASS  model server answers" || echo "  WARN  model server not answering yet (sc-core says degraded until it does)"
  v=$(health_get "$body" harness.agent)
  if [[ -f $DROP_OFF ]]; then echo "  FAIL  new harness held back (eval gate didn't pass; see the report)"; bad=1
  elif [[ $v == True || $v == true ]]; then echo "  PASS  new harness on (tools, checks, skills, timers, notes)"
  else echo "  FAIL  harness missing from health"; bad=1; fi
  if bash "$PURGE" check >/tmp/cortana-purge-check.$$ 2>&1; then echo "  PASS  test facts gone from every store"
  else echo "  FAIL  test facts still present: $(tail -1 /tmp/cortana-purge-check.$$)"; bad=1; fi
  rm -f /tmp/cortana-purge-check.$$
  if avatar_installed; then
    local up=0
    for _ in $(seq 1 15); do
      if systemctl is-active -q sc-avatar.service \
         && [[ $(curl -s -o /dev/null -w '%{http_code}' --max-time 10 "$AVATAR_URL/" || true) == 200 ]]
      then up=1; break; fi
      sleep 2
    done
    if (( up )); then echo "  PASS  ATHENA page serves at $AVATAR_URL"
    else echo "  FAIL  ATHENA page not serving"; bad=1; fi
  else echo "  SKIP  sc-avatar isn't installed"; fi
  v=$(health_get "$body" ungrounded_replies)
  if [[ -n $v ]]; then echo "  PASS  memory gate on (made-up answers caught since start: $v)"
  else echo "  FAIL  memory gate missing from health (old code still running?)"; bad=1; fi
  v=$(health_get "$body" harness.library)
  echo "  INFO  library: ${v:-none}"
  return $bad
}

if [[ $CMD == check ]]; then
  if check_all; then echo "RESULT: PASS"; exit 0; else echo "RESULT: FAIL"; exit 1; fi
fi

unfinished_run() {  # newest run that neither finished nor was undone
  local d
  for d in $(ls -1d "$BACKUPS"/2*/ 2>/dev/null | sort -r); do
    d=${d%/}
    [[ -f $d/manifest && ! -f $d/rolled-back ]] || continue
    [[ -f $d/finished ]] && return 0
    # runs from before these markers: finished if their log reached a result
    grep -Eq '^RESULT: (PASS|FAIL)' "$d/deploy.log" 2>/dev/null && return 0
    echo "$d"; return 0
  done
  return 0
}

# ── rollback ────────────────────────────────────────────────────────────
rollback_run() {
  local dir=$1 d
  [[ -f $dir/manifest ]] || die "no run at $dir"
  say "rolling back everything from $dir"
  if [[ -d $dir/athena ]] && d=$(ls -1d "$dir"/athena/*/ 2>/dev/null | tail -1) && [[ -n $d ]]; then
    SC_ATHENA_BACKUPS="$dir/athena" bash "$ATHENA" rollback "${d%/}" || warn "ATHENA rollback hit a problem ($d)"
  fi
  rm -f "$DROP_OFF"
  if [[ -f $dir/dropin-library.before ]]; then install -m 0644 "$dir/dropin-library.before" "$DROP_LIB"
  else rm -f "$DROP_LIB"; fi
  systemctl daemon-reload
  if [[ -f $dir/knowledge.created ]]; then rm -f "$(cat "$dir/knowledge.created")"{,-wal,-shm}; fi
  if [[ -d $dir/purge ]] && d=$(ls -1d "$dir"/purge/*/ 2>/dev/null | tail -1) && [[ -n $d ]]; then
    SC_PURGE_FROM_DEPLOY=1 SC_PURGE_BACKUPS="$dir/purge" bash "$PURGE" rollback "${d%/}" || warn "code/database rollback hit a problem ($d)"
  else
    systemctl restart sc-core.service || true
  fi
  [[ -f $dir/library.created ]] && rmdir "$(cat "$dir/library.created")" 2>/dev/null || true
  systemctl is-active -q sc-core.service || systemctl start sc-core.service || warn "couldn't start sc-core"
  touch "$dir/rolled-back"
  say "rolled back. Cortana is as she was before $(sed -n 's/^stamp=//p' "$dir/manifest")"
}

if [[ $CMD == rollback ]]; then
  if [[ -z $ARG ]]; then  # the newest run not already undone
    for d in $(ls -1d "$BACKUPS"/2*/ 2>/dev/null | sort -r); do
      [[ -f ${d%/}/rolled-back ]] || { ARG=${d%/}; break; }
    done
  fi
  [[ -n $ARG ]] || die "nothing to undo in $BACKUPS"
  rollback_run "${ARG%/}"
  if prev=$(unfinished_run) && [[ -n $prev ]]; then
    warn "an earlier run didn't finish either ($prev): run rollback once more to undo it too"
  fi
  exit 0
fi

# ── keep going if the connection drops ──────────────────────────────────
# A run stops sc-core for a while; if the SSH session that started it dies, bash gets SIGHUP and the
# run would die with Cortana stopped. So install and rollback re-start themselves in their own session
# (setsid, no terminal) and this terminal only watches the log. Ctrl+C or a dropped connection stops
# the watching, not the run. Reconnect and run: tail -f LOG
if [[ $CMD != check && $DRY == 0 && -z ${SC_EVERYTHING_DETACHED:-} ]]; then
  install -d -m 0700 "$BACKUPS"
  LOG=$BACKUPS/$CMD-$(date +%Y%m%d-%H%M%S).log
  : > "$LOG"
  SC_EVERYTHING_DETACHED=1 setsid nohup bash "$0" "$@" > "$LOG" 2>&1 < /dev/null &
  pid=$!
  ln -sfn "$LOG" "$BACKUPS/latest.log"
  say "running in the background (pid $pid): a dropped connection won't stop it"
  say "watching $LOG (Ctrl+C stops watching only; to watch again: tail -f $BACKUPS/latest.log)"
  tail --pid="$pid" -n +1 -f "$LOG" || true
  wait "$pid" 2>/dev/null && exit 0 || exit $?
fi

# ── install ─────────────────────────────────────────────────────────────
SRC_ID=$(git -C "$REPO" rev-parse --short HEAD 2>/dev/null || echo unknown)
say "deploying $REPO ($SRC_ID): purge, harness, avatars, library, eval gate"
llm_up || die "the model server at $(llm_url) isn't answering: start sc-llm (sudo systemctl start sc-llm) and run this again"
free_kb=$(df -Pk "$NVME" | awk 'NR==2 {print $4}')
(( free_kb > ${SC_MIN_FREE_KB:-2000000} )) || die "less than 2 GB free on $NVME"
discover_library
if prev=$(unfinished_run) && [[ -n $prev ]]; then
  if (( DRY )); then warn "an earlier run didn't finish ($prev): the real run will ask you to undo it first"
  else die "an earlier run didn't finish ($prev), so Cortana may be half updated. Undo it first: sudo bash $0 rollback"; fi
fi

if (( DRY )); then
  say "dry run: nothing below is executed"
  say "1/5 memory purge + new code:"
  SC_PURGE_FROM_DEPLOY=1 SC_PURGE_BACKUPS="$BACKUPS/<time>/purge" bash "$PURGE" --dry-run | sed 's/^/      /'
  say "2/5 ATHENA page:"
  if avatar_installed; then SC_ATHENA_BACKUPS="$BACKUPS/<time>/athena" bash "$ATHENA" --dry-run | sed 's/^/      /'
  else warn "sc-avatar isn't installed, this part would be skipped"; fi
  say "3/5 library: would make $LIBRARY if missing and write $DROP_LIB:"
  show_library
  library_dropin | sed 's/^/      /'
  say "4/5 would stop sc-core and run: $VENV/bin/python -m sc.evals --gate --trials 3 against $(llm_url)"
  say "5/5 would start sc-core and run the final check (sudo bash $0 check)"
  say "backups would go to $BACKUPS/<time>; undo: sudo bash $0 rollback"
  exit 0
fi

STAMP=$(date +%Y%m%d-%H%M%S)
RUN=$BACKUPS/$STAMP
install -d -m 0700 "$RUN"
printf 'stamp=%s\nfrom=%s\nto=%s\n' "$STAMP" "$(cat "$VENV/.sc-source" 2>/dev/null || echo unknown)" "$SRC_ID" > "$RUN/manifest"
exec > >(tee -a "$RUN/deploy.log") 2>&1
say "run folder: $RUN"

EVAL_PID=""
fail_all() {
  trap - HUP INT TERM
  if [[ -n $EVAL_PID ]] && kill -0 "$EVAL_PID" 2>/dev/null; then  # stopped mid-eval: end it first
    kill -TERM "$EVAL_PID" 2>/dev/null || true
    sleep 2; kill -KILL "$EVAL_PID" 2>/dev/null || true
  fi
  warn "$1"
  warn "rolling back everything"
  rollback_run "$RUN" || warn "rollback hit a problem: backups are in $RUN"
  echo
  echo "RESULT: FAIL ($1). Nothing changed: Cortana is as she was. Log: $RUN/deploy.log"
  exit 1
}

trap 'fail_all "the run was stopped by a signal"' HUP INT TERM

say "1/5 memory purge + new code"
if ! SC_PURGE_FROM_DEPLOY=1 SC_PURGE_BACKUPS="$RUN/purge" bash "$PURGE"; then
  # cortana-purge.sh rolls itself back when it fails
  touch "$RUN/rolled-back"
  echo "RESULT: FAIL (memory purge or code install; it rolled itself back). Log: $RUN/deploy.log"
  exit 1
fi

say "2/5 ATHENA page"
if avatar_installed; then
  SC_ATHENA_BACKUPS="$RUN/athena" bash "$ATHENA" || fail_all "ATHENA page update failed"
else
  warn "sc-avatar isn't installed: skipping the avatar page"
fi

say "3/5 offline library"
if [[ ! -d $LIBRARY ]]; then
  install -d -m 0755 "$LIBRARY" && echo "$LIBRARY" > "$RUN/library.created"
  discover_library
fi
show_library
kdb=$(dirname "$DB")/knowledge.db
[[ -e $kdb ]] || echo "$kdb" > "$RUN/knowledge.created"
install -d -m 0755 "$DROPDIR"
[[ -f $DROP_LIB ]] && cp -a "$DROP_LIB" "$RUN/dropin-library.before"
rm -f "$DROP_OFF"
library_dropin > "$DROP_LIB.new" && chmod 0644 "$DROP_LIB.new" && mv "$DROP_LIB.new" "$DROP_LIB"
for d in "${LIB_DIRS[@]}"; do
  runuser -u sc -- test -r "$d" -a -x "$d" || warn "sc-core (user sc) can't read $d, so it'll be skipped"
done
systemctl daemon-reload

EVAL=skipped
if [[ ${SC_EVERYTHING_SKIP_EVAL:-0} == 1 ]]; then
  warn "4/5 eval gate skipped (SC_EVERYTHING_SKIP_EVAL=1)"
else
  say "4/5 eval gate: every task the old way, then the new harness (this takes a while; sc-core is stopped meanwhile)"
  systemctl stop sc-core.service
  # In the background with wait: bash holds a trap until a foreground command ends, so a kill during
  # an hour-long eval would otherwise leave sc-core stopped until the eval finished.
  (cd / && SC_CONFIG="$ETC/sc.toml" exec timeout "$EVAL_TIMEOUT" "$VENV/bin/python" -I -m sc.evals --gate \
       --trials 3 --report "$RUN/eval-report.json") > >(tee "$RUN/eval.log") 2>&1 &
  EVAL_PID=$!
  set +e
  wait "$EVAL_PID"
  rc=$?
  set -e
  EVAL_PID=""
  case $rc in
    0) EVAL=passed ;;
    1) EVAL=failed ;;
    2) EVAL="not run (model not answering)" ;;
    3) EVAL="passed, but memory honesty missed: $(sed -n 's/.*memory honesty failed: //p' "$RUN/eval.log" | head -1)" ;;
    124) EVAL="timed out after ${EVAL_TIMEOUT}s" ;;
    *) EVAL="crashed (exit $rc)" ;;
  esac
  if [[ $EVAL != passed* ]]; then
    warn "eval gate $EVAL: switching the new harness off, keeping the purge and avatars"
    printf '# written by cortana-everything.sh: eval gate %s on %s\n[Service]\nEnvironment="SC_AGENT=false"\n' \
      "$EVAL" "$STAMP" > "$DROP_OFF"
    systemctl daemon-reload
  fi
fi

say "5/5 start sc-core and check"
systemctl start sc-core.service
wait_core || fail_all "sc-core didn't come back healthy"
if avatar_installed && systemctl is-active -q sc-avatar.service; then systemctl restart sc-avatar.service || true; fi
echo
say "final check"
if check_all; then
  echo
  touch "$RUN/finished"
  echo "RESULT: PASS. Eval gate $EVAL. Report: $RUN/eval-report.json"
  echo "Undo all of it: sudo bash $0 rollback"
  echo "Now press New chat on the ATHENA screen and say hello."
  exit 0
fi
if [[ -f $DROP_OFF ]] && body=$(health_json) && [[ $(health_get "$body" db) == ok ]] \
   && bash "$PURGE" check >/dev/null 2>&1; then
  touch "$RUN/finished"
  echo
  echo "RESULT: FAIL (eval gate $EVAL). The purge and avatars are in and working; the new harness is"
  echo "switched off so she answers the old way. Eval output: $RUN/eval.log"
  echo "Undo all of it: sudo bash $0 rollback"
  exit 1
fi
fail_all "the final check failed"
