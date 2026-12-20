#!/usr/bin/env bash
# sc-model: list the models sc-llm can serve, and switch which one is loaded. One model at a
# time (the Orin has 8 GB shared between CPU and GPU), as the previous build's model switcher did.
#
#   sc-model                 list models (* = loaded now)
#   sc-model use ID          switch: restart sc-llm on that model, test an answer, keep it;
#                            on any failure put the previous model back
#   sc-model current         print the loaded model's id
#
# Models are listed in /etc/sc/models.conf, one per line:  ID  FILE  CTX  [mmproj=FILE]  LABEL...
# FILE is in /opt/sc/models (the directory sc-llm's container sees). A vision model
# (Phase 9) adds mmproj=FILE, its vision-encoder GGUF; sc-llm then starts with
# --mmproj. Example:
#   huihui-qwen3-4b Huihui-Qwen3-4B-Instruct-2507-abliterated-Q4_K_M.gguf 4096  Qwen3 4B Instruct (default)
#   gemma4-e2b      gemma-4-E2B_q4_0-it.gguf                          4096  Gemma 4 E2B
set -euo pipefail
export LC_ALL=C
REG=${SC_MODELS_CONF:-/etc/sc/models.conf}
ENV_FILE=${SC_LLM_ENV:-/etc/sc/llm.env}
DIR=${SC_MODELS_DIR:-/opt/sc/models}
LLM=${SC_LLM_URL:-http://127.0.0.1:18080}
UNIT=${SC_LLM_UNIT:-sc-llm.service}
WAIT_S=${SC_MODEL_WAIT_S:-300}

die() { echo "sc-model: $*" >&2; exit 1; }
entries() { [[ -f "$REG" ]] || die "no model list at $REG"; grep -vE '^[[:space:]]*(#|$)' "$REG"; }
env_get() { sed -n "s/^$1=//p" "$ENV_FILE" | tail -1; }
loaded_file() { env_get SC_LLM_MODEL_FILE; }
id_of_file() { entries | awk -v f="$1" '$2 == f {print $1; exit}'; }
mem_cap_bytes() {
  local m; m=$(env_get SC_LLM_MEMORY)
  case "$m" in
    *[mM]) echo $(( ${m%[mM]} * 1024 * 1024 )) ;;
    *[gG]) echo $(( ${m%[gG]} * 1024 * 1024 * 1024 )) ;;
    *) echo 0 ;;
  esac
}

list() {
  local cur id file ctx label size mark
  cur=$(loaded_file)
  while read -r id file ctx label; do
    label=${label#mmproj=* }
    mark=" "; [[ "$file" == "$cur" ]] && mark="*"
    if [[ -f "$DIR/$file" ]]; then size=$(( $(stat -c %s "$DIR/$file") / 1048576 ))" MB"; else size="MISSING"; fi
    printf '%s %-18s %-9s ctx %-5s %s\n' "$mark" "$id" "$size" "$ctx" "$label"
  done < <(entries)
}

healthy() { [[ "$(curl -s -m 3 -o /dev/null -w '%{http_code}' "$LLM/health" 2>/dev/null)" == 200 ]]; }

wait_healthy() {
  local i
  for ((i = 0; i < WAIT_S; i += 3)); do healthy && return 0; sleep 3; done
  return 1
}

# A real answer, not just /health: a model that loads but can't produce text must not be kept.
# 512 tokens, because thinking-only models (Qwen3 4B Thinking 2507) ignore enable_thinking and
# think ~300 tokens before the word; 24 rolled a working model back.
answers() {
  local out
  out=$(curl -s -m 120 "$LLM/v1/chat/completions" -H 'Content-Type: application/json' \
    -d '{"messages":[{"role":"user","content":"Reply with the single word OK."}],"max_tokens":512,"temperature":0,"chat_template_kwargs":{"enable_thinking":false}}' 2>/dev/null) || return 1
  python3 -c 'import json,sys; c=json.loads(sys.argv[1])["choices"][0]["message"].get("content") or ""; sys.exit(0 if c.strip() else 1)' "$out" 2>/dev/null
}

write_env() {  # file ctx mmproj -> rewrite llm.env atomically, same owner and mode
  local tmp mmargs=""
  tmp=$(mktemp "$ENV_FILE.XXXXXX")
  # SC_LLM_MMPROJ_ARGS is split on spaces by the unit, like SC_LLM_EXTRA.
  [[ -n "${3:-}" ]] && mmargs="--mmproj /models/$3"
  awk -v f="$1" -v c="$2" -v m="$mmargs" '
    /^SC_LLM_MODEL_FILE=/  {print "SC_LLM_MODEL_FILE=" f; seen_f=1; next}
    /^SC_LLM_CTX=/         {print "SC_LLM_CTX=" c; seen_c=1; next}
    /^SC_LLM_MMPROJ_ARGS=/ {print "SC_LLM_MMPROJ_ARGS=" m; seen_m=1; next}
    {print}
    END {if (!seen_f) print "SC_LLM_MODEL_FILE=" f; if (!seen_c) print "SC_LLM_CTX=" c;
         if (!seen_m) print "SC_LLM_MMPROJ_ARGS=" m}' "$ENV_FILE" > "$tmp"
  chown --reference="$ENV_FILE" "$tmp"; chmod --reference="$ENV_FILE" "$tmp"
  mv -f "$tmp" "$ENV_FILE"
}

use() {
  local want=$1 line file ctx label mmproj prev_file prev_ctx size cap
  (( EUID == 0 )) || die "run with sudo"
  line=$(entries | awk -v id="$want" '$1 == id {print; exit}')
  [[ -n "$line" ]] || die "no model '$want' in $REG (sc-model lists them)"
  read -r _ file ctx label <<< "$line"
  mmproj=""
  if [[ "$label" == mmproj=* ]]; then
    mmproj=${label%% *}; mmproj=${mmproj#mmproj=}; label=${label#* }
    [[ -f "$DIR/$mmproj" ]] || die "$DIR/$mmproj (mmproj for $want) is missing"
    [[ "$(head -c 4 "$DIR/$mmproj")" == GGUF ]] || die "$DIR/$mmproj is not a GGUF file"
  fi
  [[ "$ctx" =~ ^[0-9]+$ ]] || die "bad context size '$ctx' for $want in $REG"
  [[ -f "$DIR/$file" ]] || die "$DIR/$file is missing"
  [[ "$(head -c 4 "$DIR/$file")" == GGUF ]] || die "$DIR/$file is not a GGUF file"
  size=$(stat -c %s "$DIR/$file")
  [[ -n "$mmproj" ]] && size=$((size + $(stat -c %s "$DIR/$mmproj")))
  cap=$(mem_cap_bytes)
  # Bigger than the container's memory cap can never load. Close to it can (Gemma 4 E2B is 97%):
  # the test answer below decides, and a failure puts the previous model back.
  if (( cap > 0 && size > cap )); then
    die "$file is $((size / 1048576)) MB; sc-llm's memory cap is $((cap / 1048576)) MB. Not switching."
  fi
  prev_file=$(loaded_file); prev_ctx=$(env_get SC_LLM_CTX)
  local prev_mm=""; [[ "$(env_get SC_LLM_MMPROJ_ARGS)" == *"$mmproj"* && -n "$mmproj" ]] && prev_mm=$mmproj
  if [[ "$file" == "$prev_file" && "$ctx" == "$prev_ctx" && "$mmproj" == "$prev_mm" ]] && healthy; then
    echo "sc-model: $want is already loaded"; return 0
  fi

  exec 8>/run/sc-model.lock
  flock -n 8 || die "another switch is running"
  cp -a "$ENV_FILE" "$ENV_FILE.prev"
  echo "sc-model: switching from $(id_of_file "$prev_file" || true) ($prev_file) to $want ($file)"
  write_env "$file" "$ctx" "$mmproj"
  systemctl restart "$UNIT"
  if wait_healthy && answers; then
    echo "sc-model: $want loaded and answering ($label)"
    logger -t sc-model "switched to $want ($file)"
    return 0
  fi
  echo "sc-model: $want did not come up or did not answer; putting $prev_file back" >&2
  journalctl -u "$UNIT" -n 15 --no-pager -o cat >&2 || true
  cp -a "$ENV_FILE.prev" "$ENV_FILE"
  systemctl restart "$UNIT"
  if wait_healthy; then echo "sc-model: back on $prev_file" >&2; else echo "sc-model: $prev_file is not healthy either: journalctl -u $UNIT" >&2; fi
  logger -t sc-model "switch to $want failed; restored $prev_file"
  exit 1
}

[[ -r "$ENV_FILE" && -r "$REG" ]] || die "can't read $ENV_FILE or $REG: run with sudo"

case "${1:-list}" in
  list) list ;;
  current) id_of_file "$(loaded_file)" ;;
  use) [[ -n "${2:-}" ]] || die "usage: sc-model use ID"; use "$2" ;;
  *) sed -n '2,13p' "$0"; exit 2 ;;
esac
