#!/usr/bin/env bash
# sc-backup: encrypted copy of Sentient Core v3's own state, for sc-backup.timer (nightly).
#
#   /etc/sc                  config, tokens, llm.env
#   /var/lib/sc/*.db         SQLite online backups (consistent while sc-core runs), integrity-checked
#   sc unit files            as installed in /etc/systemd/system
#
# The models and /opt/sc are not included: install.sh puts them back.
# Output: $SC_BACKUP_DIR/sc-<UTC stamp>.tar.age plus .sha256, newest $SC_BACKUP_KEEP kept.
# Encrypted to the age public keys in $SC_BACKUP_RECIPIENTS; refuses to write anything unencrypted.
# Settings come from /etc/sc/backup.env (read by sc-backup.service).
#
# Restore on any machine with the matching age identity:
#   age -d -i identity.txt sc-<stamp>.tar.age | tar -x      # gives ./sc/{etc-sc,var-lib-sc,units,SHA256SUMS}
#   (cd sc && sha256sum -c SHA256SUMS)
set -euo pipefail
umask 077
export LC_ALL=C

DEST=${SC_BACKUP_DIR:-/var/backups/sc}
KEEP=${SC_BACKUP_KEEP:-14}
RECIPIENTS=${SC_BACKUP_RECIPIENTS:-/etc/sc/backup.recipients}
REQUIRE_MOUNT=${SC_BACKUP_REQUIRE_MOUNT:-}
STATE=${SC_STATE_DIR:-/var/lib/sc}
CONF=${SC_CONF_DIR:-/etc/sc}
UNITS=${SC_UNIT_DIR:-/etc/systemd/system}

die() { echo "sc-backup: $*" >&2; exit 1; }

(( EUID == 0 )) || die "run as root"
command -v age >/dev/null || die "age is not installed"
grep -qE '^age1[02-9ac-hj-np-z]{20,}$' "$RECIPIENTS" 2>/dev/null \
  || die "no age public key in $RECIPIENTS; refusing to write an unencrypted backup"
[[ "$KEEP" =~ ^[1-9][0-9]*$ ]] || die "SC_BACKUP_KEEP must be a positive number"
if [[ -n "$REQUIRE_MOUNT" ]]; then
  mountpoint -q "$REQUIRE_MOUNT" || die "$REQUIRE_MOUNT is not mounted; not writing the backup to the wrong disk"
fi
[[ -d "$STATE" && -d "$CONF" ]] || die "$STATE or $CONF is missing"

mkdir -p "$DEST"
chmod 700 "$DEST"
stamp=$(date -u +%Y%m%dT%H%M%SZ)
work=$(mktemp -d "$DEST/.work-XXXXXX")
mkdir -p "$work/sc/var-lib-sc" "$work/sc/etc-sc" "$work/sc/units"

dbs=0
# The copy runs as the database's owner (sc): SQLite may create -wal/-shm files next to the
# live database, and root-owned ones would lock sc-core out of its own data.
dbtmp=$(mktemp -d -p /var/tmp sc-backup-XXXXXX)
trap 'rm -rf "$work" "$dbtmp" "$DEST/.sc-$stamp.part"' EXIT
for db in "$STATE"/*.db; do
  [[ -f "$db" ]] || continue
  owner=$(stat -c %U "$db")
  chown "$owner" "$dbtmp"
  runuser -u "$owner" -- python3 - "$db" "$dbtmp/$(basename "$db")" <<'PY' || die "SQLite backup of $db failed"
import sqlite3, sys
src = sqlite3.connect(sys.argv[1], timeout=30)
dst = sqlite3.connect(sys.argv[2])
src.backup(dst)
src.close()
result = dst.execute('pragma integrity_check').fetchone()[0]
dst.execute('pragma journal_mode=DELETE')
dst.close()
if result != 'ok':
    sys.exit(f'integrity_check: {result}')
PY
  mv "$dbtmp/$(basename "$db")" "$work/sc/var-lib-sc/"
  dbs=$((dbs + 1))
done
cp -a "$CONF/." "$work/sc/etc-sc/"
for u in "$UNITS"/sc.target "$UNITS"/sc-*.service "$UNITS"/sc-*.timer; do
  [[ -f "$u" ]] && cp -a "$u" "$work/sc/units/"
done
(cd "$work/sc" && find . -type f ! -name SHA256SUMS -print0 | sort -z | xargs -0 sha256sum > SHA256SUMS)

tar -C "$work" -cf - sc | age -R "$RECIPIENTS" -o "$DEST/.sc-$stamp.part"
head -c 22 "$DEST/.sc-$stamp.part" | grep -q '^age-encryption.org/v1' || die "age produced no age v1 file"
mv "$DEST/.sc-$stamp.part" "$DEST/sc-$stamp.tar.age"
(cd "$DEST" && sha256sum "sc-$stamp.tar.age" > "sc-$stamp.tar.age.sha256")

# Retention: keep the newest $KEEP archives (names sort by time).
mapfile -t old < <(cd "$DEST" && ls -1 sc-*.tar.age 2>/dev/null | sort | head -n -"$KEEP")
for f in "${old[@]}"; do rm -f -- "$DEST/$f" "$DEST/$f.sha256"; done

printf 'sc-backup: %s/sc-%s.tar.age (%s, %d databases, %d files); %d removed by retention, %d kept\n' \
  "$DEST" "$stamp" "$(du -h "$DEST/sc-$stamp.tar.age" | cut -f1)" "$dbs" \
  "$(wc -l < "$work/sc/SHA256SUMS")" "${#old[@]}" "$(ls -1 "$DEST"/sc-*.tar.age | wc -l)"
