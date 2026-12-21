"""deploy/v3/orin-ram.sh with stubbed systemctl, docker, curl and /proc.

Jack asked (21 Dec 2026) whether to move work off the Orin to save RAM. The desktop is the largest piece that
Cortana doesn't need: headless turns it off with a backup and checks, desktop puts it back.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "deploy" / "v3" / "orin-ram.sh"

# State lives in $FAKE/: default (boot target), active (running units, one per line), calls (log).
SYSTEMCTL = r"""#!/bin/bash
S=$FAKE
echo "systemctl $*" >> "$S/calls"
[[ $2 == --quiet ]] && set -- "$1" "$3"
case $1 in
  get-default) cat "$S/default" ;;
  set-default) echo "$2" > "$S/default" ;;
  is-active) grep -qx "$2" "$S/active"; exit $? ;;
  list-units) grep '^sc-' "$S/active" | sed 's/$/.service loaded active running x/' | sed 's/\.service\.service/.service/' ;;
  show) echo 104857600 ;;
  disable) [[ $2 == --now ]] && { grep -vx "$3" "$S/active" > "$S/a2" || true; mv "$S/a2" "$S/active"
           [[ -n ${FAKE_BREAK:-} ]] && { grep -vx "$FAKE_BREAK" "$S/active" > "$S/a2" || true; mv "$S/a2" "$S/active"; }; } ;;
  enable) ;;
  start) echo "$2" >> "$S/active" ;;
esac
exit 0
"""
DOCKER = "#!/bin/bash\n[[ $1 == stats ]] && echo 'sc-llm 2.9GiB / 3.2GiB'\nexit 0\n"
CURL = "#!/bin/bash\n[[ -f $FAKE/athena_down ]] && exit 7\nexit 0\n"


@unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("bash"), "needs bash on Linux")
class OrinRamTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.fake = self.tmp / "fake"
        self.bin = self.tmp / "bin"
        self.proc = self.tmp / "proc"
        for d in (self.fake, self.bin, self.proc):
            d.mkdir()
        for name, body in (("systemctl", SYSTEMCTL), ("docker", DOCKER), ("curl", CURL)):
            p = self.bin / name
            p.write_text(body)
            p.chmod(0o755)
        (self.fake / "default").write_text("graphical.target\n")
        (self.fake / "active").write_text("gdm3\nsc-core.service\nsc-llm.service\nsc-avatar.service\n")
        (self.fake / "calls").write_text("")
        self.meminfo = self.tmp / "meminfo"
        self.meminfo.write_text("MemTotal:        7800000 kB\nMemAvailable:    1200000 kB\n")
        shell = self.proc / "1234"
        shell.mkdir()
        (shell / "comm").write_text("gnome-shell\n")
        (shell / "status").write_text("Name:\tgnome-shell\nVmRSS:\t  307200 kB\n")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_script(self, *args, **extra):
        env = dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}", FAKE=str(self.fake),
                   SC_SYSTEMCTL=str(self.bin / "systemctl"), SC_DOCKER=str(self.bin / "docker"),
                   SC_MEMINFO=str(self.meminfo), SC_PROC=str(self.proc),
                   SC_ORIN_RAM_BACKUPS=str(self.tmp / "backups"), SC_SETTLE="0", **extra)
        return subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=60, check=False)

    def calls(self):
        return (self.fake / "calls").read_text()

    def test_report_is_read_only(self):
        r = self.run_script("report")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("1171 MB free", r.stdout)
        self.assertIn("gdm3", r.stdout)
        self.assertIn("about 300 MB", r.stdout)
        self.assertIn("docker:sc-llm", r.stdout)
        self.assertNotIn("set-default", self.calls())

    def test_dry_run_changes_nothing(self):
        r = self.run_script("--dry-run", "headless")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("would run:", r.stdout)
        self.assertEqual((self.fake / "default").read_text().strip(), "graphical.target")
        self.assertFalse((self.tmp / "backups").exists())

    def test_headless_then_desktop(self):
        r = self.run_script("headless")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("RESULT: PASS", r.stdout)
        self.assertEqual((self.fake / "default").read_text().strip(), "multi-user.target")
        self.assertNotIn("gdm3", (self.fake / "active").read_text())
        backup = next((self.tmp / "backups").iterdir())
        self.assertEqual((backup / "default-target").read_text().strip(), "graphical.target")
        self.assertEqual((backup / "display-managers").read_text().strip(), "gdm3")
        r = self.run_script("desktop")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.fake / "default").read_text().strip(), "graphical.target")
        self.assertIn("gdm3", (self.fake / "active").read_text())

    def test_rolls_back_when_a_service_stops(self):
        r = self.run_script("headless", FAKE_BREAK="sc-llm.service")
        self.assertEqual(r.returncode, 1)
        self.assertIn("CHECK FAIL: sc-llm.service stopped", r.stdout)
        self.assertIn("RESULT: ROLLED BACK", r.stdout)
        self.assertEqual((self.fake / "default").read_text().strip(), "graphical.target")
        self.assertIn("gdm3", (self.fake / "active").read_text())

    def test_rolls_back_when_athena_is_down(self):
        (self.fake / "athena_down").write_text("")
        r = self.run_script("headless")
        self.assertEqual(r.returncode, 1)
        self.assertIn("ATHENA does not answer", r.stdout)
        self.assertEqual((self.fake / "default").read_text().strip(), "graphical.target")

    def test_nothing_to_do_when_already_headless(self):
        (self.fake / "default").write_text("multi-user.target\n")
        (self.fake / "active").write_text("sc-core.service\n")
        r = self.run_script("headless")
        self.assertEqual(r.returncode, 0)
        self.assertIn("Nothing to do", r.stdout)


if __name__ == "__main__":
    unittest.main()
