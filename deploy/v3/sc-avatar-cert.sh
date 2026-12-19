#!/usr/bin/env bash
# sc-avatar-cert: get or renew ATHENA's Tailscale certificate (installed as /usr/local/sbin/sc-avatar-cert
# by deploy/v3/athena-rework.sh; sc-avatar-cert.timer runs it weekly). Restarts sc-avatar only when the
# certificate changed.
#
#   sc-avatar-cert [NAME] [--no-restart]    NAME: the Orin's tailnet name (default: from tailscale status)
set -euo pipefail
export LC_ALL=C
TLS=${SC_TLS_DIR:-/etc/sc/tls}
NAME=""; RESTART=1
for a in "$@"; do
  case "$a" in
    --no-restart) RESTART=0 ;;
    -*) echo "unknown option: $a" >&2; exit 2 ;;
    *) NAME=$a ;;
  esac
done
command -v tailscale >/dev/null 2>&1 || { echo "tailscale is not installed" >&2; exit 1; }
if [[ -z $NAME ]]; then
  NAME=$(tailscale status --json | python3 -I -c 'import json, sys
print((json.load(sys.stdin).get("Self") or {}).get("DNSName", "").rstrip("."))')
fi
[[ $NAME == *.ts.net ]] || { echo "no tailnet name (got '${NAME:-nothing}')" >&2; exit 1; }
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
# Fails with a clear message when HTTPS certificates are off for the tailnet.
tailscale cert --cert-file "$tmp/ts.crt" --key-file "$tmp/ts.key" "$NAME" >/dev/null
openssl x509 -in "$tmp/ts.crt" -noout -checkend 86400 >/dev/null || { echo "certificate expires within a day" >&2; exit 1; }
if cmp -s "$tmp/ts.crt" "$TLS/ts.crt" && cmp -s "$tmp/ts.key" "$TLS/ts.key"; then
  echo "certificate for $NAME unchanged"
  exit 0
fi
install -d -m 0755 "$TLS"
install -m 0644 "$tmp/ts.crt" "$TLS/ts.crt"
# sc-avatar runs as user sc: the key is readable by that group only
if [[ $EUID -eq 0 ]] && getent group sc >/dev/null 2>&1; then
  install -m 0640 -g sc "$tmp/ts.key" "$TLS/ts.key"
else
  install -m 0600 "$tmp/ts.key" "$TLS/ts.key"
fi
echo "certificate for $NAME installed in $TLS"
if (( RESTART )) && systemctl is-active --quiet sc-avatar.service; then
  systemctl restart sc-avatar.service
fi
