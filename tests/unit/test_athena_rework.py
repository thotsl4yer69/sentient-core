"""deploy/v3/athena-rework.sh in a temp folder with stubbed systemctl, udevadm, tailscale and athena-update.

Jack asked on 17 Dec (Melbourne) to rebuild ATHENA with three picks: Cortana only in one dark theme, one
HTTPS address with a Tailscale certificate, and the media stack off the Orin. This script puts the page
and the honest status on the Orin. It must change nothing on --dry-run, keep a backup of everything it
touches, roll itself back when a check fails, and put it all back on `rollback`.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "deploy" / "v3" / "athena-rework.sh"

SYSTEMCTL = r"""#!/bin/bash
echo "$*" >> "$FAKE_STATE/calls"
now=0; [[ $2 == --now ]] && { now=1; set -- "$1" "${@:3}"; }
case $1 in
  is-enabled) cat "$FAKE_STATE/$2.enabled" 2>/dev/null || echo disabled ;;
  is-active) [[ $2 == --quiet ]] && exit 1; echo inactive ;;
  enable) for u in "${@:2}"; do echo enabled > "$FAKE_STATE/$u.enabled"; done ;;
  disable) for u in "${@:2}"; do echo disabled > "$FAKE_STATE/$u.enabled"; done ;;
esac
exit 0
"""
UDEVADM = '#!/bin/bash\necho "udevadm $*" >> "$FAKE_STATE/calls"\n'
TAILSCALE = r"""#!/bin/bash
case $1 in
  status) echo '{"Self":{"DNSName":"nano-desktop.tail1234.ts.net."}}' ;;
  cert) [[ -f $FAKE_STATE/no-https ]] && { echo "HTTPS is off for this tailnet" >&2; exit 1; }
        while [[ $# -gt 0 ]]; do case $1 in --cert-file) cp "$FAKE_CERT" "$2"; shift ;; --key-file) cp "$FAKE_KEY" "$2"; shift ;; esac; shift; done ;;
esac
"""
ATHENA_UPDATE = r"""#!/bin/bash
echo "athena-update $*" >> "$FAKE_STATE/calls"
if [[ $1 == rollback ]]; then echo old > "$FAKE_STATE/page"; exit 0; fi
[[ $1 == --dry-run ]] && exit 0
mkdir -p "$SC_ATHENA_BACKUPS/20261219-000000/web"
cat "$FAKE_STATE/new_page" > "$FAKE_STATE/page"
"""


class Fake(BaseHTTPRequestHandler):
    page = "new"

    def log_message(self, *args):
        pass

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/healthz":
            body = {"status": "ok"}
        elif path == "/api/apps":
            body = {"summary": "14 of 14 up", "apps": []}
        elif path == "/api/status":
            body = {"core": True, "gpu_pct": 12.5}
        elif path == "/api/ps":
            body = {"models": [{"size": 2 << 30, "size_vram": 2 << 30}]}
        else:
            html = b'<html><dialog id="settings"></dialog></html>' if Fake.page == "new" else b"<html>old</html>"
            self.send_response(200)
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("bash") and shutil.which("openssl"),
                     "Linux with bash and openssl only")
class AthenaReworkTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="rework-test-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.state = self.root / "state"
        self.state.mkdir()
        (self.state / "sc-voice.service.enabled").write_text("enabled\n")
        (self.state / "sc-feed.service.enabled").write_text("enabled\n")
        (self.state / "new_page").write_text("new\n")
        bin_ = self.root / "bin"
        bin_.mkdir()
        for name, body in (("systemctl", SYSTEMCTL), ("udevadm", UDEVADM), ("tailscale", TAILSCALE)):
            (bin_ / name).write_text(body)
            (bin_ / name).chmod(0o755)
        au = self.root / "athena-update.sh"
        au.write_text(ATHENA_UPDATE)
        venv = self.root / "opt" / "venv" / "bin"
        venv.mkdir(parents=True)
        (venv / "python").symlink_to(sys.executable)
        self.pkg = self.root / "site" / "sc"
        self.pkg.mkdir(parents=True)
        (self.pkg / "apps.py").write_text("OLD_APPS = 1\n")
        (self.pkg / "agent.py").write_text("OLD_AGENT = 1\n")
        self.units = self.root / "units"
        self.units.mkdir()
        (self.units / "sc-feed.service").write_text("[Service]\nExecStart=/bin/true\n")
        self.etc = self.root / "etc"
        (self.etc / "tls").mkdir(parents=True)
        cert, key = self.root / "ts.crt", self.root / "ts.key"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "30", "-subj",
                        "/CN=nano-desktop.tail1234.ts.net", "-keyout", str(key), "-out", str(cert)],
                       check=True, capture_output=True)
        Fake.page = "new"
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.env = {"PATH": f"{bin_}:{os.environ.get('PATH', '/usr/bin:/bin')}", "HOME": str(self.root),
                    "SC_DEPLOY_TEST": "1", "SC_PREFIX": str(self.root / "opt"), "SC_ETC": str(self.etc),
                    "SC_NVME": str(self.root / "nvme"), "SC_UNIT_DIR": str(self.units),
                    "SC_UDEV_DIR": str(self.root / "udev"), "SC_SBIN": str(self.root / "sbin"),
                    "SC_PKG_DIR": str(self.pkg), "SC_ATHENA_UPDATE": str(au), "SC_ATHENA_URL": url,
                    "SC_AGENT_URL": url, "SC_WAIT_S": "3", "FAKE_STATE": str(self.state),
                    "FAKE_CERT": str(cert), "FAKE_KEY": str(key)}
        (self.root / "udev").mkdir()
        (self.root / "sbin").mkdir()

    def _run(self, *args):
        return subprocess.run(["bash", str(SCRIPT), *args], env=self.env, capture_output=True, text=True,
                              timeout=120, check=False)

    def _enabled(self, unit):
        return (self.state / f"{unit}.enabled").read_text().strip()

    def test_dry_run_changes_nothing(self):
        r = self._run("--dry-run")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("dry run: nothing changed", r.stdout)
        self.assertIn("nano-desktop.tail1234.ts.net", r.stdout)
        self.assertEqual((self.pkg / "apps.py").read_text(), "OLD_APPS = 1\n")
        self.assertTrue((self.units / "sc-feed.service").exists())
        self.assertFalse(list((self.root / "udev").iterdir()))
        self.assertFalse((self.root / "nvme").exists())
        self.assertEqual(self._enabled("sc-voice.service"), "enabled")
        self.assertIn("athena-update --dry-run", (self.state / "calls").read_text())

    def test_apply_then_rollback(self):
        r = self._run()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((self.pkg / "apps.py").read_text(), (REPO / "sc" / "apps.py").read_text())
        self.assertEqual((self.pkg / "agent.py").read_text(), (REPO / "sc" / "agent.py").read_text())
        self.assertFalse((self.units / "sc-feed.service").exists())
        self.assertEqual(self._enabled("sc-feed.service"), "disabled")
        self.assertEqual(self._enabled("sc-voice.service"), "disabled")
        self.assertIn('SYSTEMD_WANTS}+="sc-voice.service"', (self.root / "udev" / "99-sc-voice.rules").read_text())
        drop = (self.units / "sc-avatar.service.d" / "50-one-address.conf").read_text()
        self.assertIn("SC_AVATAR_URL=https://nano-desktop.tail1234.ts.net:8781/", drop)
        self.assertTrue((self.etc / "tls" / "ts.crt").is_file() and (self.etc / "tls" / "ts.key").is_file())
        self.assertTrue((self.root / "sbin" / "sc-avatar-cert").is_file())
        self.assertEqual(self._enabled("sc-avatar-cert.timer"), "enabled")
        self.assertIn("services: 14 of 14 up", r.stdout)
        self.assertIn("2048 MB", r.stdout)
        self.assertIn("https://nano-desktop.tail1234.ts.net:8781/", r.stdout)
        backup = next((self.root / "nvme" / "backups" / "athena-rework").iterdir())
        self.assertTrue((backup / "athena-update").is_dir())

        u = self._run("rollback")
        self.assertEqual(u.returncode, 0, u.stdout + u.stderr)
        self.assertEqual((self.pkg / "apps.py").read_text(), "OLD_APPS = 1\n")
        self.assertEqual((self.pkg / "agent.py").read_text(), "OLD_AGENT = 1\n")
        self.assertTrue((self.units / "sc-feed.service").exists())
        self.assertEqual(self._enabled("sc-feed.service"), "enabled")
        self.assertEqual(self._enabled("sc-voice.service"), "enabled")
        self.assertFalse((self.root / "udev" / "99-sc-voice.rules").exists())
        self.assertFalse((self.units / "sc-avatar.service.d" / "50-one-address.conf").exists())
        self.assertFalse((self.root / "sbin" / "sc-avatar-cert").exists())
        self.assertEqual((self.state / "page").read_text().strip(), "old")

    def test_without_tailnet_https_there_is_no_redirect(self):
        (self.state / "no-https").write_text("")
        r = self._run()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("Tailscale gave no certificate", r.stdout)
        self.assertFalse((self.units / "sc-avatar.service.d" / "50-one-address.conf").exists())
        self.assertIn("as before", r.stdout)

    def test_a_failed_check_rolls_back_by_itself(self):
        Fake.page = "old"  # sc-avatar still serves the old page after the update
        r = self._run()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("serves the old page", r.stdout + r.stderr)
        self.assertEqual((self.pkg / "apps.py").read_text(), "OLD_APPS = 1\n")
        self.assertTrue((self.units / "sc-feed.service").exists())
        self.assertEqual(self._enabled("sc-voice.service"), "enabled")
        self.assertFalse((self.units / "sc-avatar.service.d" / "50-one-address.conf").exists())


if __name__ == "__main__":
    unittest.main()
