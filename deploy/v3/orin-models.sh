#!/usr/bin/env bash
# orin-models.sh: newer models for sc-llm, and NVIDIA's Jetson skills, on a running Orin.
# The default model is never changed here: switching stays `sudo sc-model use ID`.
#
#   sudo bash deploy/v3/orin-models.sh [--dry-run] add      fetch the models in deploy/v3/models.pins
#                                                           (size + sha256 checked, resumable) to the
#                                                           NVMe and list them in /etc/sc/models.conf
#   sudo bash deploy/v3/orin-models.sh [--dry-run] bench [ID...]
#                                                           load each model in turn (sc-model), time an
#                                                           answer and a tool call, record memory, then
#                                                           put the model you had back. Cortana can't
#                                                           answer while it runs (about a minute a model)
#   sudo bash deploy/v3/orin-models.sh audit                read-only: NVIDIA memory audit, llama.cpp
#                                                           flag advice and the headless-mode plan
#   sudo bash deploy/v3/orin-models.sh [--dry-run] tune     NVIDIA's --no-mmap advice for sc-llm, measured:
#                                                           kept only if the model still answers at least
#                                                           85% as fast and RAM goes up by 100 MB or more
#   sudo bash deploy/v3/orin-models.sh [--dry-run] undo     put back the newest add/tune backup
#
# Backups (models.conf, llm.env, the list of files add created) go to
# /mnt/orin-ai/backups/orin-models/<time>; reports (bench, audit, tune) to .../reports/<time>.
set -euo pipefail
export LC_ALL=C

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd "$HERE/../.." && pwd)
ETC=${SC_ETC:-/etc/sc}
CONF=${SC_MODELS_CONF:-$ETC/models.conf}
ENV_FILE=${SC_LLM_ENV:-$ETC/llm.env}
DIR=${SC_MODELS_DIR:-/opt/sc/models}
NVME=${SC_NVME:-/mnt/orin-ai}
STORE=${SC_MODELS_STORE:-$NVME/models/gguf}
PINS=${SC_MODELS_PINS:-$REPO/deploy/v3/models.pins}
EXAMPLE=${SC_MODELS_EXAMPLE:-$REPO/deploy/v3/models.conf.example}
BACKUPS=${SC_ORIN_MODELS_BACKUPS:-$NVME/backups/orin-models}
SKILLS=${SC_NVIDIA_SKILLS:-$REPO/tools/nvidia-skills/skills}
SMOKE=$REPO/tools/model_smoke.py
SC_MODEL=${SC_MODEL_CMD:-sc-model}
LLM=${SC_LLM_URL:-http://127.0.0.1:18080}
UNIT=${SC_LLM_UNIT:-sc-llm.service}
WAIT_S=${SC_LLM_WAIT_S:-300}
SPARE_BYTES=${SC_SPARE_BYTES:-1073741824}   # keep 1 GiB free on the NVMe after a download
TUNE_MIN_MB=${SC_TUNE_MIN_MB:-100}

DRY=0; CMD=""; ARGS=()
for a in "$@"; do
  case "$a" in
    --dry-run) DRY=1 ;;
    -h|--help) sed -n '2,23p' "$0"; exit 0 ;;
    add|bench|audit|tune|undo) if [[ -z $CMD ]]; then CMD=$a; else ARGS+=("$a"); fi ;;
    -*) echo "unknown option: $a (try --help)" >&2; exit 2 ;;
    *) [[ -n $CMD ]] || { echo "unknown command: $a (try --help)" >&2; exit 2; }; ARGS+=("$a") ;;
  esac
done
[[ -n $CMD ]] || { sed -n '2,23p' "$0"; exit 2; }

say()  { printf '\033[1m[models]\033[0m %s\n' "$*"; }
warn() { printf '\033[33m[models] WARNING:\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[31m[models] ERROR:\033[0m %s\n' "$*" >&2; exit 1; }

# SC_DEPLOY_TEST=1 is for tests/unit/test_orin_models.py (temp folders, stubbed systemctl/curl/sc-model).
[[ $EUID -eq 0 || ${SC_DEPLOY_TEST:-0} == 1 ]] || die "run with sudo"
command -v python3 >/dev/null || die "python3 not found"

pins() { grep -vE '^[[:space:]]*(#|$)' "$PINS"; }
pin_field() { pins | awk -v id="$1" -v n="$2" '$1 == id {print $n; exit}'; }
conf_ids() { [[ -f $CONF ]] && grep -vE '^[[:space:]]*(#|$)' "$CONF" | awk '{print $1}'; }
env_get() { [[ -f $ENV_FILE ]] || return 0; sed -n "s/^$1=//p" "$ENV_FILE" | tail -1 | sed 's/^"\(.*\)"$/\1/'; }
mb() { echo $(( $1 / 1048576 )); }
sha_of() { sha256sum "$1" | cut -d' ' -f1; }
size_of() { stat -c %s "$1"; }
good_file() {  # FILE BYTES SHA: the file is there, the right size, a GGUF, and its sha256 matches
  [[ -f $1 && $(size_of "$1") == "$2" ]] && [[ $(head -c 4 "$1") == GGUF ]] && [[ $(sha_of "$1") == "$3" ]]
}
stamp() { date +%Y%m%d-%H%M%S; }
reports_dir() { local d; d=$BACKUPS/reports/$(stamp); install -d -m 0755 "$d"; echo "$d"; }

healthy() { [[ "$(curl -s -m 3 -o /dev/null -w '%{http_code}' "$LLM/health" 2>/dev/null)" == 200 ]]; }
wait_healthy() {
  local i
  for ((i = 0; i < WAIT_S; i += 3)); do healthy && return 0; sleep 3; done
  return 1
}
mem_kb() { awk -v k="$1:" '$1 == k {print $2}' /proc/meminfo; }
llm_mem_mb() {  # sc-llm container's memory use in MB (docker stats), empty if unknown
  local raw
  raw=$(docker stats --no-stream --format '{{.MemUsage}}' sc-llm 2>/dev/null | head -1 | cut -d/ -f1) || return 0
  python3 -c 'import re, sys
m = re.match(r"\s*([\d.]+)\s*([KMG]i?B|B)", sys.argv[1] or "")
if m:
    f = {"B": 1 / 1048576, "KiB": 1 / 1024, "KB": 1 / 1024, "MiB": 1, "MB": 1, "GiB": 1024, "GB": 1024}[m.group(2)]
    print(int(float(m.group(1)) * f))' "$raw"
}
smoke() {  # ID REPORT: run tools/model_smoke.py against sc-llm; prints its JSON line
  python3 -I "$SMOKE" --url "$LLM" --id "$1" --timeout 180 --report "$2" || true
}
json_get() {  # FILE KEY.PATH
  python3 -I -c 'import json, sys
try:
    v = json.load(open(sys.argv[1]))
    for k in sys.argv[2].split("."):
        v = v.get(k) if isinstance(v, dict) else None
    print("" if v is None else v)
except (OSError, ValueError):
    print("")' "$1" "$2"
}

# ── add ───────────────────────────────────────────────────────────────────
fetch_one() {  # ID FILE BYTES SHA URL RUN
  local id=$1 file=$2 bytes=$3 sha=$4 url=$5 run=$6 dest store part avail need tries
  dest=$DIR/$file
  if good_file "$dest" "$bytes" "$sha"; then say "$id: $file is already in $DIR (sha256 ok)"; return 0; fi
  [[ -e $dest ]] && die "$dest exists but isn't the pinned file (size or sha256 differs); move it away first"
  [[ $sha =~ ^[0-9a-f]{64}$ && $sha != 0000000000000000000000000000000000000000000000000000000000000000 ]] \
    || die "$id has no sha256 pin in $PINS"
  store=$STORE/$file
  if [[ $(realpath -m "$DIR") == $(realpath -m "$STORE") ]]; then store=$dest; fi
  if (( DRY )); then
    if good_file "$store" "$bytes" "$sha"; then say "would link $store into $DIR"
    else say "would download $id ($(mb "$bytes") MB) to $store, check sha256 ${sha:0:12}…, link it into $DIR"; fi
    return 0
  fi
  install -d -m 0755 "$(dirname "$store")"
  if ! good_file "$store" "$bytes" "$sha"; then
    [[ -e $store ]] && die "$store exists but isn't the pinned file; move it away first"
    part=$store.partial
    avail=$(df --output=avail -B1 "$(dirname "$store")" | tail -1)
    need=$(( bytes + SPARE_BYTES - $( [[ -f $part ]] && size_of "$part" || echo 0) ))
    (( avail >= need )) || die "$(dirname "$store") has $(mb "$avail") MB free; $id needs $(mb "$need") MB (with 1 GB spare)"
    say "$id: downloading $(mb "$bytes") MB to $store (resumes if stopped; re-run add to continue)"
    tries=0
    until (( $( [[ -f $part ]] && size_of "$part" || echo 0) == bytes )); do
      (( tries++ < 20 )) || die "$id: download keeps failing; $part is kept, re-run add to resume"
      curl -fL --retry 3 --speed-limit 1024 --speed-time 120 -C - -o "$part" "$url" \
        || { warn "$id: download interrupted, resuming"; sleep 5; }
      if [[ -f $part ]] && (( $(size_of "$part") > bytes )); then rm -f "$part"; die "$id: download is bigger than pinned; removed it"; fi
    done
    [[ $(head -c 4 "$part") == GGUF && $(sha_of "$part") == "$sha" ]] || { rm -f "$part"; die "$id: sha256 doesn't match the pin; removed the download"; }
    chmod 0644 "$part"
    mv "$part" "$store"
    echo "$store" >> "$run/added.txt"
  fi
  if [[ $store != "$dest" ]]; then
    ln "$store" "$dest" 2>/dev/null || cp --reflink=auto "$store" "$dest"
    chmod 0644 "$dest"
    echo "$dest" >> "$run/added.txt"
  fi
  say "$id: $file ready in $DIR"
}

cmd_add() {
  local ids=("${ARGS[@]}") id file bytes sha url run line added=0
  [[ -f $PINS ]] || die "no $PINS"
  [[ -f $CONF ]] || die "no $CONF: this isn't a v3 Orin with sc-model"
  [[ -d $DIR ]] || die "no $DIR"
  (( ${#ids[@]} )) || mapfile -t ids < <(pins | awk '{print $1}')
  run=$BACKUPS/$(stamp)
  if (( ! DRY )); then install -d -m 0700 "$run"; cp -a "$CONF" "$run/models.conf"; echo add > "$run/kind"; : > "$run/added.txt"; fi
  for id in "${ids[@]}"; do
    read -r _ file bytes sha url < <(pins | awk -v id="$id" '$1 == id') || die "no model '$id' in $PINS"
    [[ -n ${url:-} ]] || die "no model '$id' in $PINS"
    fetch_one "$id" "$file" "$bytes" "$sha" "$url" "${run:-}"
    if grep -qx "$id" <<<"$(conf_ids)"; then say "$id is already in $CONF"; continue; fi
    line=$(awk -v id="$id" '$1 == id {print; exit}' "$EXAMPLE")
    [[ -n $line ]] || die "$id has no line in $EXAMPLE"
    if (( DRY )); then say "would add to $CONF: $line"; else printf '%s\n' "$line" >> "$CONF"; added=1; say "added to $CONF: $id"; fi
  done
  if (( DRY )); then say "dry run: nothing changed"; return 0; fi
  (( added )) || [[ -s $run/added.txt ]] || say "nothing new"
  say "backup: $run (undo: sudo bash $0 undo)"
  say "the loaded model is unchanged ($($SC_MODEL current 2>/dev/null || env_get SC_LLM_MODEL_FILE))"
  $SC_MODEL 2>/dev/null || true
  say "compare them: sudo bash $0 bench    switch for real: sudo sc-model use ${ids[0]}"
}

# ── bench ─────────────────────────────────────────────────────────────────
ORIG=""
put_back() {
  [[ -n $ORIG ]] || return 0
  if [[ "$($SC_MODEL current 2>/dev/null || true)" != "$ORIG" ]]; then
    say "putting $ORIG back"
    $SC_MODEL use "$ORIG" || warn "could not put $ORIG back: run sudo sc-model use $ORIG"
  fi
}

cmd_bench() {
  local ids=("${ARGS[@]}") id rep present cur
  command -v "$SC_MODEL" >/dev/null || die "sc-model is not installed"
  cur=$($SC_MODEL current 2>/dev/null || true)
  [[ -n $cur ]] || die "sc-model can't tell which model is loaded; check sudo sc-model"
  if (( ! ${#ids[@]} )); then
    ids=("$cur")
    while read -r id; do [[ $id != "$cur" ]] && grep -qx "$id" <<<"$(conf_ids)" && ids+=("$id"); done < <(pins | awk '{print $1}')
  fi
  for id in "${ids[@]}"; do
    present=$($SC_MODEL 2>/dev/null | awk -v id="$id" '{sub(/^\*/, ""); if ($1 == id) print ($2 == "MISSING" ? "missing" : "ok")}' | head -1)
    [[ $present == ok ]] || die "$id is not in $CONF or its file is missing (run: sudo bash $0 add)"
  done
  if (( DRY )); then
    say "would load in turn: ${ids[*]} (Cortana can't answer during each switch), time an answer and a tool call,"
    say "record memory, then put $cur back"
    return 0
  fi
  rep=$(reports_dir)
  ORIG=$cur
  trap 'put_back' EXIT
  trap 'warn "interrupted"; exit 1' INT TERM
  for id in "${ids[@]}"; do
    say "── $id"
    if [[ "$($SC_MODEL current 2>/dev/null || true)" != "$id" ]]; then
      if ! $SC_MODEL use "$id"; then echo "{\"id\": \"$id\", \"ok\": false, \"error\": \"did not load\"}" > "$rep/$id.json"; continue; fi
    fi
    smoke "$id" "$rep/$id.warmup.json" >/dev/null   # first request pays for CUDA warm-up
    smoke "$id" "$rep/$id.json"
    printf '{"mem_free_mb": %s, "mem_available_mb": %s, "llm_container_mb": "%s"}\n' \
      "$(( $(mem_kb MemFree) / 1024 ))" "$(( $(mem_kb MemAvailable) / 1024 ))" "$(llm_mem_mb)" > "$rep/$id.mem.json"
    if [[ -x $SKILLS/jetson-memory-audit/scripts/audit.sh ]]; then
      bash "$SKILLS/jetson-memory-audit/scripts/audit.sh" > "$rep/$id.audit.json" 2>/dev/null || rm -f "$rep/$id.audit.json"
    fi
  done
  put_back; trap - EXIT
  say "results (Orin GPU, warm, thinking off; saved in $rep):"
  printf '  %-22s %-6s %-6s %-8s %-10s %-10s %s\n' model answer tool "tok/s" "prompt ms" "free MB" "sc-llm MB"
  for id in "${ids[@]}"; do
    printf '  %-22s %-6s %-6s %-8s %-10s %-10s %s\n' "$id" \
      "$(json_get "$rep/$id.json" answer.ok)" "$(json_get "$rep/$id.json" tool.ok)" \
      "$(json_get "$rep/$id.json" answer.tok_s)" "$(json_get "$rep/$id.json" answer.prompt_ms)" \
      "$(json_get "$rep/$id.mem.json" mem_free_mb)" "$(json_get "$rep/$id.mem.json" llm_container_mb)"
  done
  say "loaded now: $($SC_MODEL current 2>/dev/null || echo unknown) (unchanged). Switch: sudo sc-model use ID"
}

# ── audit (read-only) ─────────────────────────────────────────────────────
cmd_audit() {
  local rep a extra
  [[ -x $SKILLS/jetson-memory-audit/scripts/audit.sh ]] || die "NVIDIA skills not found at $SKILLS"
  if (( DRY )); then say "audit is read-only; it would save audit, advice and headless plan JSON under $BACKUPS/reports"; return 0; fi
  rep=$(reports_dir)
  a=$rep/audit.json
  if ! bash "$SKILLS/jetson-memory-audit/scripts/audit.sh" > "$a" 2> "$rep/audit.err"; then
    die "NVIDIA's memory audit couldn't read this machine ($(head -1 "$rep/audit.err")): run it on the Orin"
  fi
  python3 -I "$SKILLS/jetson-inference-mem-tune/scripts/recommend.py" --audit "$a" --runtime llama-cpp \
    --workload llm-server --human > "$rep/llama-cpp-advice.json" 2>&1 || true
  bash "$SKILLS/jetson-headless-mode/scripts/plan.sh" --audit "$a" --human > "$rep/headless-plan.json" 2>&1 || true
  extra=$(env_get SC_LLM_EXTRA)
  python3 -I - "$rep" "$extra" <<'PY'
import json, os, sys
rep, extra = sys.argv[1], sys.argv[2]
def load(name):
    try:
        return json.load(open(os.path.join(rep, name)))
    except (OSError, ValueError):
        return {}
a, adv, plan = load("audit.json"), load("llama-cpp-advice.json"), load("headless-plan.json")
m = a.get("memory_kb", {})
print(f"  device: {a.get('variant') or a.get('sku')}, L4T {a.get('l4t_version')}, "
      f"{round(m.get('total', 0) / 1048576, 1)} GB total, {round(m.get('available', 0) / 1024)} MB available, "
      f"{round(m.get('free', 0) / 1024)} MB free")
top = (a.get("procrank_top") or [])[:3]
if top:
    print("  biggest users: " + ", ".join(f"{p.get('cmd')} {round(p.get('pss_kb', 0) / 1024)} MB" for p in top))
nv = a.get("nvmap") or {}
if nv.get("readable"):
    print(f"  GPU (NvMap): {round(nv.get('total_kb', 0) / 1024)} MB; " + ", ".join(
        f"{c.get('name') or c.get('cmd')} {round((c.get('kb') or c.get('total_kb') or 0) / 1024)} MB"
        for c in (nv.get("top_clients") or [])[:3]))
flags = adv.get("launch_flags") or []
if flags:
    have = extra.split()
    print("  NVIDIA llama.cpp advice: " + " ".join(flags))
    if "--no-mmap" in flags and "--no-mmap" not in have:
        print("    sc-llm runs without --no-mmap: 'orin-models.sh tune' tries it and keeps it only if it helps")
recs = plan.get("recommendations") or []
if recs:
    print(f"  headless mode would free up to {plan.get('estimated_total_savings_mb', '?')} MB (NVIDIA's upper bound), by: "
          + ", ".join(r.get("knob", "?") for r in recs[:6]))
    print("    not applied: it turns the Orin's desktop off at boot. Plan: " + os.path.join(rep, "headless-plan.json"))
else:
    print("  headless mode: nothing to turn off (already headless, or the plan couldn't be built)")
PY
  say "saved: $rep"
}

# ── tune (--no-mmap, measured) ────────────────────────────────────────────
write_extra() {  # NEW_VALUE: rewrite SC_LLM_EXTRA in llm.env, same owner and mode
  local tmp; tmp=$(mktemp "$ENV_FILE.XXXXXX")
  awk -v v="$1" '/^SC_LLM_EXTRA=/ {print "SC_LLM_EXTRA=" v; seen=1; next} {print} END {if (!seen) print "SC_LLM_EXTRA=" v}' \
    "$ENV_FILE" > "$tmp"
  chown --reference="$ENV_FILE" "$tmp"; chmod --reference="$ENV_FILE" "$tmp"
  mv -f "$tmp" "$ENV_FILE"
}
measure() {  # LABEL DIR: smoke + memory after the model has settled
  local label=$1 d=$2
  sleep "${SC_SETTLE_S:-10}"
  smoke "$(${SC_MODEL} current 2>/dev/null || echo model)" "$d/$label.warmup.json" >/dev/null
  smoke "$(${SC_MODEL} current 2>/dev/null || echo model)" "$d/$label.json" >/dev/null
  printf '{"mem_free_mb": %s, "mem_available_mb": %s, "llm_container_mb": "%s"}\n' \
    "$(( $(mem_kb MemFree) / 1024 ))" "$(( $(mem_kb MemAvailable) / 1024 ))" "$(llm_mem_mb)" > "$d/$label.mem.json"
}
restart_llm() { systemctl restart "$UNIT"; wait_healthy; }

cmd_tune() {
  local extra run rep verdict
  [[ -f $ENV_FILE ]] || die "no $ENV_FILE"
  extra=$(env_get SC_LLM_EXTRA)
  if [[ " $extra " == *" --no-mmap "* ]]; then say "sc-llm already runs with --no-mmap; nothing to do"; return 0; fi
  healthy || die "sc-llm isn't answering now (journalctl -u $UNIT); fix that before measuring"
  if (( DRY )); then
    say "would measure sc-llm now (answer, tool call, tok/s, free RAM, sc-llm's memory), then set"
    say "  SC_LLM_EXTRA=${extra:+$extra }--no-mmap in $ENV_FILE, restart sc-llm (about a minute without Cortana),"
    say "  measure again, and keep it only if it answers, is at least 85% as fast, and frees $TUNE_MIN_MB MB or more;"
    say "  otherwise put $ENV_FILE back and restart"
    return 0
  fi
  run=$BACKUPS/$(stamp); install -d -m 0700 "$run"; cp -a "$ENV_FILE" "$run/llm.env"; echo tune > "$run/kind"
  rep=$(reports_dir)
  say "measuring with the current flags ($extra)"
  measure before "$rep"
  trap 'warn "interrupted: putting $ENV_FILE back"; cp -a "$run/llm.env" "$ENV_FILE"; systemctl restart "$UNIT"; exit 1' INT TERM
  say "restarting sc-llm with --no-mmap"
  write_extra "${extra:+$extra }--no-mmap"
  if restart_llm; then measure after "$rep"; else echo '{"ok": false, "error": "did not come up"}' > "$rep/after.json"; fi
  verdict=$(python3 -I - "$rep" "$TUNE_MIN_MB" <<'PY'
import json, os, sys
rep, min_mb = sys.argv[1], int(sys.argv[2])
def load(n):
    try:
        return json.load(open(os.path.join(rep, n)))
    except (OSError, ValueError):
        return {}
b, a, bm, am = load("before.json"), load("after.json"), load("before.mem.json"), load("after.mem.json")
def num(d, *ks):
    for k in ks:
        d = d.get(k) if isinstance(d, dict) else None
    try:
        return float(d)
    except (TypeError, ValueError):
        return None
bt, at = num(b, "answer", "tok_s"), num(a, "answer", "tok_s")
freed = (num(am, "mem_free_mb") or 0) - (num(bm, "mem_free_mb") or 0)
lb, la = num(bm, "llm_container_mb"), num(am, "llm_container_mb")
cont = (lb - la) if lb is not None and la is not None else 0
ok = bool(a.get("ok")) and bt and at and at >= 0.85 * bt and max(freed, cont) >= min_mb
print("keep" if ok else "revert", f"tok/s {bt} -> {at}; free RAM {freed:+.0f} MB; sc-llm memory {-cont:+.0f} MB")
PY
)
  trap - INT TERM
  if [[ $verdict == keep* ]]; then
    say "kept --no-mmap: ${verdict#keep }"
    say "backup: $run (undo: sudo bash $0 undo)"
  else
    warn "no gain, putting the old flags back: ${verdict#revert }"
    cp -a "$run/llm.env" "$ENV_FILE"
    restart_llm || warn "sc-llm isn't healthy after putting the flags back: journalctl -u $UNIT"
    rm -rf "$run"
  fi
  say "measurements: $rep"
}

# ── undo ──────────────────────────────────────────────────────────────────
cmd_undo() {
  local last loaded f restart=0
  last=$(find "$BACKUPS" -mindepth 1 -maxdepth 1 -type d -name '2*' ! -name '*.undone' 2>/dev/null | sort | tail -1 || true)
  [[ -n $last ]] || die "no backup in $BACKUPS to put back"
  loaded=$(env_get SC_LLM_MODEL_FILE)
  if [[ -s $last/added.txt ]]; then
    while read -r f; do
      [[ $(basename "$f") == "$loaded" ]] && die "sc-llm is running $loaded, which add fetched: switch back first (sudo sc-model use huihui-qwen3-4b)"
    done < "$last/added.txt"
  fi
  if (( DRY )); then
    say "would put back $last ($(cat "$last/kind" 2>/dev/null || echo backup)):"
    [[ -f $last/models.conf ]] && say "  $CONF"
    [[ -f $last/llm.env ]] && say "  $ENV_FILE, then restart sc-llm"
    [[ -s $last/added.txt ]] && sed 's/^/      delete /' "$last/added.txt"
    return 0
  fi
  say "putting back $last"
  [[ -f $last/models.conf ]] && cp -a "$last/models.conf" "$CONF"
  if [[ -f $last/llm.env ]] && ! cmp -s "$last/llm.env" "$ENV_FILE"; then cp -a "$last/llm.env" "$ENV_FILE"; restart=1; fi
  if [[ -s $last/added.txt ]]; then
    while read -r f; do [[ -f $f ]] && rm -f "$f" && say "deleted $f"; done < "$last/added.txt"
  fi
  if (( restart )); then restart_llm || warn "sc-llm isn't healthy: journalctl -u $UNIT"; fi
  mv "$last" "$last.undone"
  say "done"
}

case $CMD in
  add) cmd_add ;;
  bench) cmd_bench ;;
  audit) cmd_audit ;;
  tune) cmd_tune ;;
  undo) cmd_undo ;;
esac
