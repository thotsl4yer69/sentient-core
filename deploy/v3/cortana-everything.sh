#!/usr/bin/env bash
# cortana-everything.sh: one run that puts all of this branch on the Orin, proves it, and undoes
# itself if it doesn't work.
#
#   sudo bash deploy/v3/cortana-everything.sh --dry-run    say what it would do, change nothing
#   sudo bash deploy/v3/cortana-everything.sh              do it, then print RESULT: PASS or FAIL
#   sudo bash deploy/v3/cortana-everything.sh check        just the final check (exit 0 = PASS)
#   sudo bash deploy/v3/cortana-everything.sh rollback     undo the newest run, all parts
#   sudo bash deploy/v3/cortana-everything.sh rollback DIR undo a specific run
#   sudo bash deploy/v3/cortana-everything.sh status       how the newest run ended, and is sc-core up
#   sudo bash deploy/v3/cortana-everything.sh recover      get sc-core running again after a run was cut
#                                                          off (harness off until an eval passes)
#
# Safe to start from a phone: the install runs as its own systemd unit (cortana-everything-<time>),
# so closing the SSH window doesn't stop it. This window only follows the log; if it drops, check
# later with "status". Whatever happens (a failure, Ctrl-C, a kill, the unit being stopped),
# sc-core is started again before the script exits, with the new harness off unless the eval
# gate passed. Every run writes its one-line result to <run folder>/RESULT.
#
# What it does, in order (each part has its own backup inside one run folder):
#   1. Memory purge + new code (deploy/v3/cortana-purge.sh): backs up the sc package, sc.db and
#      voice.toml, installs this checkout into /opt/sc/venv (the harness, the learning upgrade and
#      the avatar server code), wipes the made-up test facts, restarts sc-core and checks it.
#   2. ATHENA page (deploy/v3/athena-update.sh): swappable avatars, one loaded at a time. Skipped
#      with a warning if sc-avatar isn't installed.
#   3. Offline library: a systemd drop-in pointing sc-core at text folders, ZIM files and a running
#      kiwix-serve, whichever exist on the NVMe. Nothing is downloaded, copied or installed.
#      /mnt/orin-ai/library is made as the place to drop your own notes and manuals.
#   4. Eval gate: sc-core stopped, then python -m sc.evals runs 40 real tasks twice (old way, new
#      harness) against the loaded model. The new harness stays on only if it passes the bar.
#   5. sc-core started, then the final check: health, harness, purge clean, avatar page, library.
# If parts 1, 2, 3 or 5 fail, everything is rolled back. If only the eval gate fails, the purge
# and avatars stay, the harness is switched off with a drop-in, and the result says FAIL so you know.
# Her personality file is not touched.
#
# Settings (environment): SC_LIBRARY_DIRS="dir1:dir2" adds text folders, SC_KIWIX_URL forces a
# kiwix-serve address, SC_EVERYTHING_SKIP_EVAL=1 skips step 4 (the result then says so),
# SC_DEPLOY_NO_DETACH=1 runs in this window instead of as a systemd unit (a dropped SSH session
# still leaves sc-core running, but the run stops there).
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
EVAL_TIMEOUT=${SC_EVAL_TIMEOUT_S:-3600}
MIN_FREE_KB=${SC_MIN_FREE_KB:-2000000}
SELF=$(readlink -f "${BASH_SOURCE[0]}")
REPO=$(cd "$(dirname "$SELF")/../.." && pwd)
PURGE=$REPO/deploy/v3/cortana-purge.sh
ATHENA=$REPO/deploy/v3/athena-update.sh

DRY=0; CMD=install; ARG=""
for a in "$@"; do
  case "$a" in
    --dry-run) DRY=1 ;;
    install|check|rollback|status|recover) CMD=$a ;;
    -h|--help) sed -n '2,44p' "$SELF"; exit 0 ;;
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
discover_library() {
  local d z u
  local -a candidates=("$LIBRARY" "$NVME/vault" "$NVME/Vault" "$NVME/knowledge" "$NVME/docs" "$NVME/notes"
                       "$NVME/blackbox/vault" "$NVME/blackbox/Vault" "$NVME/BLACKBOX/Vault" "$NVME/BLACKBOX/vault")
  if [[ -n ${SC_LIBRARY_DIRS:-} ]]; then IFS=: read -r -a extra <<<"$SC_LIBRARY_DIRS"; candidates+=("${extra[@]}"); fi
  for d in "${candidates[@]}"; do
    [[ -d $d ]] || continue
    d=$(readlink -f "$d")
    [[ " ${LIB_DIRS[*]} " == *" $d "* ]] || LIB_DIRS+=("$d")
  done
  while IFS= read -r -d '' z; do LIB_ZIMS+=("$z"); done \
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
  v=$(health_get "$body" harness.library)
  echo "  INFO  library: ${v:-none}"
  return $bad
}

if [[ $CMD == check ]]; then
  if check_all; then echo "RESULT: PASS"; exit 0; else echo "RESULT: FAIL"; exit 1; fi
fi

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
    SC_PURGE_BACKUPS="$dir/purge" bash "$PURGE" rollback "${d%/}" || warn "code/database rollback hit a problem ($d)"
  else
    systemctl restart sc-core.service || true
  fi
  [[ -f $dir/library.created ]] && rmdir "$(cat "$dir/library.created")" 2>/dev/null || true
  say "rolled back. Cortana is as she was before $(sed -n 's/^stamp=//p' "$dir/manifest")"
}

if [[ $CMD == rollback ]]; then
  dir=${ARG:-$(ls -1d "$BACKUPS"/*/ 2>/dev/null | tail -1)}
  [[ -n $dir ]] || die "no runs in $BACKUPS"
  rollback_run "${dir%/}"
  exit 0
fi

# ── status / recover ────────────────────────────────────────────────────
latest_run() { local d; d=$(ls -1d "$BACKUPS"/*/ 2>/dev/null | tail -1); echo "${d%/}"; }
unit_for() { echo "cortana-everything-$(basename "$1").service"; }
run_result() {  # the run's RESULT line; runs made before RESULT files existed only have it in the log
  local dir=$1
  if [[ -s $dir/RESULT ]]; then head -1 "$dir/RESULT"
  elif [[ -f $dir/deploy.log ]]; then grep -a '^RESULT:' "$dir/deploy.log" | tail -1 || true
  fi
}
harness_off_dropin() {  # harness_off_dropin REASON
  install -d -m 0755 "$DROPDIR"
  printf '# written by cortana-everything.sh: %s\n[Service]\nEnvironment="SC_AGENT=false"\n' "$1" > "$DROP_OFF"
  systemctl daemon-reload
}

if [[ $CMD == status ]]; then
  dir=${ARG:-$(latest_run)}; dir=${dir%/}
  say "sc-core: $(systemctl is-active sc-core.service 2>/dev/null || true)"
  if [[ -f $DROP_OFF ]]; then say "new harness: off ($(sed -n '1s/^# written by cortana-everything.sh: //p' "$DROP_OFF"))"
  else say "new harness: not switched off"; fi
  if [[ -z $dir ]]; then say "no runs yet in $BACKUPS"; exit 0; fi
  say "newest run: $dir"
  if systemctl is-active -q "$(unit_for "$dir")" 2>/dev/null; then
    say "still running. Follow it: sudo journalctl -fu $(unit_for "$dir")"
    exit 0
  fi
  res=$(run_result "$dir")
  if [[ -n $res ]]; then echo "$res"
  else echo "RESULT: none. The run was cut off before it finished. Run: sudo bash $SELF recover"; fi
  if [[ -f $dir/deploy.log ]]; then say "last lines of its log:"; tail -n 12 "$dir/deploy.log" | sed 's/^/      /'; fi
  [[ -f $dir/eval.log ]] && { say "last lines of the eval:"; tail -n 5 "$dir/eval.log" | sed 's/^/      /'; }
  exit 0
fi

if [[ $CMD == recover ]]; then
  dir=$(latest_run)
  if [[ -n $dir ]] && systemctl is-active -q "$(unit_for "$dir")" 2>/dev/null; then
    die "a deploy is still running ($(unit_for "$dir")). Watch it: sudo bash $SELF status"
  fi
  if [[ -n $dir && -z $(run_result "$dir") ]]; then
    say "the newest run ($dir) was cut off before the eval gate passed: switching the new harness off"
    harness_off_dropin "recovered after an interrupted run $(basename "$dir")"
    echo "RESULT: INTERRUPTED (recovered later with the harness off). Log: $dir/deploy.log" > "$dir/RESULT"
  fi
  say "starting sc-core"
  systemctl start sc-core.service
  if ! wait_core; then
    warn "sc-core didn't answer within ${HEALTH_WAIT}s. Look at: sudo journalctl -u sc-core -n 50"
    [[ -n $dir ]] && warn "or undo the whole run: sudo bash $SELF rollback $dir"
    exit 1
  fi
  check_all || true
  say "Cortana is answering again. To try the new harness, run the deploy again (sudo bash $SELF)."
  exit 0
fi

# ── install ─────────────────────────────────────────────────────────────
SRC_ID=$(git -C "$REPO" rev-parse --short HEAD 2>/dev/null || echo unknown)
say "deploying $REPO ($SRC_ID): purge, harness, avatars, library, eval gate"
llm_up || die "the model server at $(llm_url) isn't answering: start sc-llm (sudo systemctl start sc-llm) and run this again"
free_kb=$(df -Pk "$NVME" | awk 'NR==2 {print $4}')
(( free_kb > MIN_FREE_KB )) || die "less than $(( MIN_FREE_KB / 1000000 )) GB free on $NVME"
discover_library

if (( DRY )); then
  say "dry run: nothing below is executed"
  say "1/5 memory purge + new code:"
  SC_PURGE_BACKUPS="$BACKUPS/<time>/purge" bash "$PURGE" --dry-run | sed 's/^/      /'
  say "2/5 ATHENA page:"
  if avatar_installed; then SC_ATHENA_BACKUPS="$BACKUPS/<time>/athena" bash "$ATHENA" --dry-run | sed 's/^/      /'
  else warn "sc-avatar isn't installed, this part would be skipped"; fi
  say "3/5 library: would make $LIBRARY if missing and write $DROP_LIB:"
  show_library
  library_dropin | sed 's/^/      /'
  say "4/5 would stop sc-core and run: $VENV/bin/python -m sc.evals --gate (80 runs against $(llm_url))"
  say "5/5 would start sc-core and run the final check (sudo bash $0 check)"
  say "the install would run as systemd unit cortana-everything-<time>, so a dropped SSH session can't stop it"
  say "backups would go to $BACKUPS/<time>; undo: sudo bash $0 rollback"
  exit 0
fi

STAMP=${SC_EVERYTHING_STAMP:-$(date +%Y%m%d-%H%M%S)}
RUN=$BACKUPS/$STAMP

# ── run as a systemd unit so the SSH session can't kill it ──────────────
# The 16 Dec run was started over SSH from a phone; when the session dropped, SIGHUP killed the
# script during the eval with sc-core stopped, and nothing started it again. Now the install runs
# under systemd and this window only follows the log.
if [[ ${SC_DEPLOY_DETACHED:-0} != 1 && ${SC_DEPLOY_NO_DETACH:-0} != 1 ]] && command -v systemd-run >/dev/null 2>&1; then
  UNIT=cortana-everything-$STAMP.service
  setenv=(--setenv=SC_DEPLOY_DETACHED=1 --setenv=SC_EVERYTHING_STAMP="$STAMP" --setenv=PATH="$PATH")
  while IFS='=' read -r -d '' k v; do
    [[ $k == SC_* && $k != SC_DEPLOY_DETACHED && $k != SC_EVERYTHING_STAMP ]] && setenv+=(--setenv="$k=$v")
  done < <(env -0)
  systemd-run --quiet --collect --unit="$UNIT" --description="Cortana deploy $STAMP" \
    --property=KillMode=mixed --property=TimeoutStopSec=180 "${setenv[@]}" \
    /bin/bash "$SELF" install >/dev/null || die "couldn't start the deploy as a systemd unit (try SC_DEPLOY_NO_DETACH=1)"
  say "running as $UNIT: it's safe to close this window."
  say "check it any time: sudo bash $SELF status"
  for _ in $(seq 1 20); do [[ -f $RUN/deploy.log ]] && break; sleep 0.5; done
  pid=$(systemctl show -p MainPID --value "$UNIT" 2>/dev/null || echo 0)
  if [[ -f $RUN/deploy.log ]]; then
    if [[ ${pid:-0} =~ ^[1-9][0-9]*$ ]]; then tail -n +1 -f --pid="$pid" "$RUN/deploy.log" 2>/dev/null || true
    else cat "$RUN/deploy.log"; fi
  else
    journalctl -u "$UNIT" --no-pager -n 30 2>/dev/null || true
  fi
  res=$(run_result "$RUN")
  [[ $res == "RESULT: PASS"* ]] && exit 0
  [[ -n $res ]] || say "no result yet: sudo bash $SELF status"
  exit 1
fi

install -d -m 0700 "$RUN"
printf 'stamp=%s\nfrom=%s\nto=%s\n' "$STAMP" "$(cat "$VENV/.sc-source" 2>/dev/null || echo unknown)" "$SRC_ID" > "$RUN/manifest"
exec > >(tee -a "$RUN/deploy.log") 2>&1
say "run folder: $RUN"

# ── whatever happens, sc-core ends up running ───────────────────────────
EVAL=not-reached; CORE_STOPPED=0; EVAL_PID=""; FINISHED=0
finish() {  # finish CODE "RESULT: ..." [more lines]: print, record, exit
  local code=$1; shift
  echo
  printf '%s\n' "$@"
  printf '%s\n' "$1" > "$RUN/RESULT"
  FINISHED=1
  exit "$code"
}
on_exit() {
  local code=$?
  (( FINISHED )) && return
  trap '' HUP INT TERM PIPE
  # the terminal (and tee) may be gone: write straight to the log from here on
  exec >>"$RUN/deploy.log" 2>&1
  echo
  warn "the deploy stopped early (exit $code, signal ${SIGNAL:-none}): making sure sc-core runs"
  if [[ -n $EVAL_PID ]] && kill -0 "$EVAL_PID" 2>/dev/null; then
    kill -TERM "$EVAL_PID" 2>/dev/null || true
    sleep 2; kill -KILL "$EVAL_PID" 2>/dev/null || true
  fi
  if [[ $EVAL != passed && $EVAL != skipped ]]; then
    harness_off_dropin "deploy $STAMP stopped early (eval gate $EVAL)" || true
  fi
  if (( CORE_STOPPED )) || ! systemctl is-active -q sc-core.service; then
    systemctl start sc-core.service || warn "couldn't start sc-core: sudo systemctl start sc-core"
  fi
  local line="RESULT: INTERRUPTED (stopped during the run, signal ${SIGNAL:-none}, exit $code). sc-core was started again"
  [[ $EVAL != passed && $EVAL != skipped ]] && line+=" with the new harness off"
  line+=". Undo all of it: sudo bash $SELF rollback $RUN"
  echo "$line"
  echo "$line" > "$RUN/RESULT"
}
trap on_exit EXIT
trap 'SIGNAL=HUP; exit 129' HUP
trap 'SIGNAL=INT; exit 130' INT
trap 'SIGNAL=TERM; exit 143' TERM

fail_all() {
  warn "$1"
  warn "rolling back everything"
  rollback_run "$RUN" || warn "rollback hit a problem: backups are in $RUN"
  systemctl is-active -q sc-core.service || systemctl start sc-core.service || true
  finish 1 "RESULT: FAIL ($1). Nothing changed: Cortana is as she was. Log: $RUN/deploy.log"
}

say "1/5 memory purge + new code"
if ! SC_PURGE_BACKUPS="$RUN/purge" bash "$PURGE"; then
  # cortana-purge.sh rolls itself back when it fails
  systemctl is-active -q sc-core.service || systemctl start sc-core.service || true
  finish 1 "RESULT: FAIL (memory purge or code install; it rolled itself back). Log: $RUN/deploy.log"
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
  say "4/5 eval gate: 40 tasks, old way then new harness (this takes a while; sc-core is stopped meanwhile)"
  EVAL=running
  CORE_STOPPED=1
  systemctl stop sc-core.service
  # In the background with wait, so a signal reaches the trap at once (bash holds traps until a
  # foreground command ends) and the trap can stop the eval before starting sc-core again.
  (cd / && SC_CONFIG="$ETC/sc.toml" exec timeout "$EVAL_TIMEOUT" "$VENV/bin/python" -I -m sc.evals --gate \
       --report "$RUN/eval-report.json") > >(tee "$RUN/eval.log") 2>&1 &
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
    124) EVAL="timed out after ${EVAL_TIMEOUT}s" ;;
    *) EVAL="crashed (exit $rc)" ;;
  esac
  if [[ $EVAL != passed ]]; then
    warn "eval gate $EVAL: switching the new harness off, keeping the purge and avatars"
    harness_off_dropin "eval gate $EVAL on $STAMP"
  fi
fi

say "5/5 start sc-core and check"
systemctl start sc-core.service
CORE_STOPPED=0
wait_core || fail_all "sc-core didn't come back healthy"
if avatar_installed && systemctl is-active -q sc-avatar.service; then systemctl restart sc-avatar.service || true; fi
echo
say "final check"
if check_all; then
  finish 0 "RESULT: PASS. Eval gate $EVAL. Report: $RUN/eval-report.json" \
    "Undo all of it: sudo bash $SELF rollback" \
    "Now press New chat on the ATHENA screen and say hello."
fi
if [[ -f $DROP_OFF ]] && body=$(health_json) && [[ $(health_get "$body" db) == ok ]] \
   && bash "$PURGE" check >/dev/null 2>&1; then
  finish 1 "RESULT: FAIL (eval gate $EVAL). The purge and avatars are in and working; the new harness is switched off so she answers the old way. Eval output: $RUN/eval.log" \
    "Undo all of it: sudo bash $SELF rollback"
fi
fail_all "the final check failed"
