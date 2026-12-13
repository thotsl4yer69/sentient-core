#!/usr/bin/env bash
# Check sc unit files with systemd-analyze verify, and fail on any problem it reports for them.
#
#   deploy/v3/verify-units.sh [--allow-missing-exec] DIR UNIT...
#
# install.sh runs it on the installed units; CI runs it on deploy/v3/units with
# --allow-missing-exec, because /opt/sc and /usr/local/sbin/sc-backup are not installed there.
# systemd-analyze also reports on other units it loads (on nano-desktop: snapd, nvargus,
# nvs-service); those lines are shown but do not fail the check. Every line that names one
# of UNIT is an error, except "Command ... is not executable" with --allow-missing-exec.
set -uo pipefail
allow_missing=0
if [[ "${1:-}" == --allow-missing-exec ]]; then allow_missing=1; shift; fi
(( $# >= 2 )) || { echo "usage: $0 [--allow-missing-exec] DIR UNIT..." >&2; exit 2; }
dir=$1; shift
command -v systemd-analyze >/dev/null || { echo "verify-units: systemd-analyze not found" >&2; exit 1; }
for u in "$@"; do [[ -f "$dir/$u" ]] || { echo "verify-units: $dir/$u does not exist" >&2; exit 1; }; done

out=$(cd "$dir" && systemd-analyze verify "$@" 2>&1)
rc=$?
errors=0
while IFS= read -r line; do
  [[ -z "$line" ]] && continue
  ours=0
  for u in "$@"; do [[ "$line" == *"$u"* ]] && { ours=1; break; }; done
  if (( ! ours )); then printf '  (other unit, not checked) %s\n' "$line"; continue; fi
  if (( allow_missing )) && [[ "$line" == *"is not executable: No such file or directory"* ]]; then
    printf '  (not installed here) %s\n' "$line"; continue
  fi
  printf '  ERROR %s\n' "$line" >&2
  errors=$((errors + 1))
done <<< "$out"

if (( errors )); then
  echo "verify-units: $errors problem(s) in $*" >&2
  exit 1
fi
if (( rc != 0 )) && [[ -z "$out" ]]; then
  echo "verify-units: systemd-analyze exited $rc without saying why" >&2
  exit 1
fi
echo "verify-units: $# unit file(s) ok"
