#!/usr/bin/env bash
# library-no-blackbox.sh: take BLACKBOX's vault out of Cortana's offline library on a running Orin.
#
#   sudo bash deploy/v3/library-no-blackbox.sh --dry-run   say what it would change, change nothing
#   sudo bash deploy/v3/library-no-blackbox.sh             do it, then show the library count
#   sudo bash deploy/v3/library-no-blackbox.sh undo        put back the newest backup (drop-in + index)
#
# What it does:
#   1. Backs up sc-core's library drop-in (60-cortana-library.conf) and Cortana's library index
#      (knowledge.db) into /mnt/orin-ai/backups/library-no-blackbox/<time>.
#   2. Stops sc-core, removes every folder or ZIM file with "blackbox" in its path from the drop-in,
#      and deletes the passages from those folders from the index, so she can't find them.
#   3. Starts sc-core and prints the library line from its health report, plus how many BLACKBOX
#      passages are left in the index (should be 0).
# BLACKBOX itself (its files, its service, its vault) is not touched. If sc-core doesn't come back,
# the backup is put back automatically.
set -euo pipefail
export LC_ALL=C

PREFIX=${SC_PREFIX:-/opt/sc}
VENV=$PREFIX/venv
DB=${SC_DB:-/var/lib/sc/sc.db}
ETC=${SC_ETC:-/etc/sc}
NVME=${SC_NVME:-/mnt/orin-ai}
BACKUPS=${SC_LIBFIX_BACKUPS:-$NVME/backups/library-no-blackbox}
DROPDIR=${SC_DROPIN_DIR:-/etc/systemd/system/sc-core.service.d}
DROP_LIB=$DROPDIR/60-cortana-library.conf
HEALTH_WAIT=${SC_HEALTH_WAIT_S:-180}

DRY=0; CMD=apply
for a in "$@"; do
  case "$a" in
    --dry-run) DRY=1 ;;
    apply|undo) CMD=$a ;;
    -h|--help) sed -n '2,16p' "$0"; exit 0 ;;
    *) echo "unknown argument: $a (try --help)" >&2; exit 2 ;;
  esac
done

say()  { printf '\033[1m[library]\033[0m %s\n' "$*"; }
warn() { printf '\033[33m[library] WARNING:\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[31m[library] ERROR:\033[0m %s\n' "$*" >&2; exit 1; }

# SC_DEPLOY_TEST=1 is for tests/unit/test_library_no_blackbox.py (stubbed systemctl/curl, temp folder).
[[ $EUID -eq 0 || ${SC_DEPLOY_TEST:-0} == 1 ]] || die "run with sudo"
[[ -x $VENV/bin/python ]] || die "$VENV not found: this isn't a v3 Orin"
PY=("$VENV/bin/python" -I)

knowledge_db() {  # where sc-core keeps the library index: SC_KNOWLEDGE_DB if the unit sets it, else beside sc.db
  local env v
  env=$(systemctl show sc-core.service -p Environment --value 2>/dev/null || true)
  v=$(tr ' ' '\n' <<<"$env" | sed -n 's/^"\{0,1\}SC_KNOWLEDGE_DB=//p' | tr -d '"' | tail -1)
  [[ -n $v ]] && echo "$v" || echo "$(dirname "$DB")/knowledge.db"
}
KDB=$(knowledge_db)

health_json() {
  local url tok=""
  url=$( (cd / && SC_CONFIG="$ETC/sc.toml" "${PY[@]}" -c 'from sc.config import load_settings
s = load_settings()
print(("https" if s.tls_cert else "http") + f"://127.0.0.1:{s.bind_port}/healthz")' 2>/dev/null) \
        || echo "http://127.0.0.1:8770/healthz")
  [[ -r "$ETC/tokens" ]] && tok=$(awk '!/^[[:space:]]*(#|$)/ && $2 ~ /chat/ {print $3; exit}' "$ETC/tokens")
  if [[ -n $tok ]]; then curl -sk --max-time 10 -H @- "$url" <<<"Authorization: Bearer $tok" || true
  else curl -sk --max-time 10 "$url" || true; fi
}
health_get() {
  "${PY[@]}" -c 'import json, sys
try:
    v = json.loads(sys.argv[1] or "{}")
    for k in sys.argv[2].split("."):
        v = v.get(k) if isinstance(v, dict) else None
    print("" if v is None else v)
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

# The drop-in with every blackbox entry taken out of SC_KNOWLEDGE_DIRS and SC_KNOWLEDGE_ZIMS.
clean_dropin() {
  "${PY[@]}" - "$1" <<'PY'
import re, sys
out = []
for line in open(sys.argv[1], encoding="utf-8").read().splitlines():
    m = re.match(r'^(Environment="(SC_KNOWLEDGE_DIRS|SC_KNOWLEDGE_ZIMS)=)(.*)"$', line)
    if m:
        keep = [p for p in m.group(3).split(",") if p and "blackbox" not in p.lower()]
        line = m.group(1) + ",".join(keep) + '"'
    out.append(line)
print("\n".join(out))
PY
}
# Count (or delete, with "delete") the index rows whose file path has blackbox in it.
index_blackbox() {
  [[ -f $KDB ]] || { echo 0; return 0; }
  "${PY[@]}" - "$KDB" "${1:-count}" <<'PY'
import sqlite3, sys
db = sqlite3.connect(sys.argv[1], isolation_level=None)
have = {r[0] for r in db.execute("SELECT name FROM sqlite_master")}
if "passages" not in have:
    print(0); sys.exit()
bb = "lower(path) LIKE '%blackbox%'"
n = db.execute(f"SELECT COUNT(*) FROM passages WHERE {bb}").fetchone()[0]
if sys.argv[2] == "delete" and n:
    db.execute("BEGIN IMMEDIATE")
    if "passages_fts" in have:
        db.execute(f"DELETE FROM passages_fts WHERE rowid IN (SELECT id FROM passages WHERE {bb})")
    db.execute(f"DELETE FROM passages WHERE {bb}")
    if "files" in have:
        db.execute(f"DELETE FROM files WHERE {bb}")
    db.execute("COMMIT")
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
print(n)
PY
}
show_result() {
  local body
  body=$(health_json)
  say "sc-core health: db=$(health_get "$body" db), library: $(health_get "$body" harness.library)"
  say "BLACKBOX passages left in Cortana's index: $(index_blackbox count)"
  [[ -f $DROP_LIB ]] && say "library folders: $(sed -n 's/^Environment="SC_KNOWLEDGE_DIRS=\(.*\)"$/\1/p' "$DROP_LIB")"
}

restore() {  # restore DIR: put the drop-in and index back as they were, restart sc-core
  local dir=$1 f
  systemctl stop sc-core.service || true
  if [[ -f $dir/dropin.conf ]]; then install -m 0644 "$dir/dropin.conf" "$DROP_LIB"; fi
  if [[ -f $dir/knowledge.db ]]; then
    for f in "$KDB" "$KDB-wal" "$KDB-shm"; do rm -f "$f"; done
    cp -a "$dir/knowledge.db" "$KDB"
  fi
  systemctl daemon-reload
  systemctl start sc-core.service
}

if [[ $CMD == undo ]]; then
  last=$(ls -1d "$BACKUPS"/2*/ 2>/dev/null | sort | tail -1 || true)
  [[ -n $last ]] || die "no backup in $BACKUPS to put back"
  if (( DRY )); then say "would put back ${last%/} (drop-in and library index) and restart sc-core"; exit 0; fi
  say "putting back ${last%/}"
  restore "${last%/}"
  wait_core || warn "sc-core didn't answer within ${HEALTH_WAIT}s: check journalctl -u sc-core"
  show_result
  exit 0
fi

[[ -f $DROP_LIB ]] || die "$DROP_LIB not found: Cortana has no library drop-in, so there is nothing to take out"
new=$(clean_dropin "$DROP_LIB")
bb_rows=$(index_blackbox count)
if [[ $new == "$(cat "$DROP_LIB")" && $bb_rows == 0 ]]; then
  say "BLACKBOX is already out of Cortana's library; nothing to change"
  show_result
  exit 0
fi

if (( DRY )); then
  say "would back up $DROP_LIB and $KDB to $BACKUPS/<time>"
  say "would write $DROP_LIB as:"
  sed 's/^/      /' <<<"$new"
  say "would delete $bb_rows BLACKBOX passage(s) from $KDB, then restart sc-core"
  say "undo afterwards: sudo bash $0 undo"
  exit 0
fi

RUN=$BACKUPS/$(date +%Y%m%d-%H%M%S)
install -d -m 0700 "$RUN"
cp -a "$DROP_LIB" "$RUN/dropin.conf"
say "backup: $RUN"
systemctl stop sc-core.service
trap 'warn "interrupted: putting the backup back"; restore "$RUN"; exit 1' INT TERM
if [[ -f $KDB ]]; then
  "${PY[@]}" -c 'import sqlite3, sys
src = sqlite3.connect(sys.argv[1]); dst = sqlite3.connect(sys.argv[2])
src.backup(dst); dst.close(); src.close()' "$KDB" "$RUN/knowledge.db"
fi
printf '%s\n' "$new" > "$DROP_LIB.new" && chmod 0644 "$DROP_LIB.new" && mv "$DROP_LIB.new" "$DROP_LIB"
say "deleted $(index_blackbox delete) BLACKBOX passage(s) from the library index"
systemctl daemon-reload
systemctl start sc-core.service
trap - INT TERM
if ! wait_core; then
  warn "sc-core didn't come back within ${HEALTH_WAIT}s: putting the backup back"
  restore "$RUN"
  wait_core || true
  show_result
  die "not changed; see journalctl -u sc-core"
fi
show_result
say "done. Undo: sudo bash $0 undo"
