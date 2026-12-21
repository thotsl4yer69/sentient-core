"""deploy/v3/home-rooms.sh in a temp folder with stubbed systemctl and curl.

On 21 Dec 2026 Jack sent the floor plan and asked for it in everything. The script swaps only
sc/home.py in the installed package for the rooms-aware one, restarts sc-core, and puts the old
file back when the new one doesn't import or sc-core doesn't come back.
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
SCRIPT = REPO / "deploy" / "v3" / "home-rooms.sh"

SYSTEMCTL = r"""#!/bin/bash
echo "$*" >> "$FAKE_STATE/calls"
case $1 in
  restart) [[ -f $FAKE_STATE/down ]] && echo inactive > "$FAKE_STATE/sc-core" || echo active > "$FAKE_STATE/sc-core" ;;
esac
exit 0
"""
CURL = r"""#!/bin/bash
[[ $(cat "$FAKE_STATE/sc-core" 2>/dev/null) == active ]] && { echo -n 200; exit 0; }
echo -n 000; exit 7
"""
# The venv's python, pointed at a copy of the package so find_spec("sc.home") lands in the temp folder.
PYTHON = """#!/bin/bash
args=(); for a in "$@"; do [[ $a == -I ]] || args+=("$a"); done
PYTHONPATH="$FAKE_SITE" exec {exe} "${{args[@]}}"
"""
OLD_HOME = '"""home.py before rooms"""\nclass Catalog:\n    pass\n'


@unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("bash"), "Linux with bash only")
class HomeRoomsTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="home-rooms-test-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.state = self.root / "state"
        self.state.mkdir()
        (self.state / "sc-core").write_text("active\n")
        bin_ = self.root / "bin"
        bin_.mkdir()
        for name, body in (("systemctl", SYSTEMCTL), ("curl", CURL)):
            (bin_ / name).write_text(body)
            (bin_ / name).chmod(0o755)
        self.site = self.root / "site"
        shutil.copytree(REPO / "sc", self.site / "sc", ignore=shutil.ignore_patterns("__pycache__", "web"))
        self.dest = self.site / "sc" / "home.py"
        self.dest.write_text(OLD_HOME)
        venv = self.root / "opt" / "venv" / "bin"
        venv.mkdir(parents=True)
        (venv / "python").write_text(PYTHON.format(exe=sys.executable))
        (venv / "python").chmod(0o755)
        self.backups = self.root / "backups"
        self.env = {"PATH": f"{bin_}:{os.environ.get('PATH', '/usr/bin:/bin')}", "HOME": str(self.root),
                    "FAKE_STATE": str(self.state), "FAKE_SITE": str(self.site), "SC_DEPLOY_TEST": "1",
                    "SC_PREFIX": str(self.root / "opt"), "SC_HOME_BACKUPS": str(self.backups),
                    "SC_HEALTH_URL": "http://127.0.0.1:1/healthz", "SC_ETC": str(self.root / "etc")}

    def run_script(self, *args):
        return subprocess.run(["bash", str(SCRIPT), *args], check=False, env=self.env, capture_output=True, text=True,
                              timeout=180)

    def test_dry_run_changes_nothing(self):
        r = self.run_script("--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("dry run: nothing changed", r.stdout)
        self.assertEqual(self.dest.read_text(), OLD_HOME)
        self.assertFalse((self.state / "calls").exists())

    def test_install_then_rollback(self):
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.dest.read_text(), (REPO / "sc" / "home.py").read_text())
        self.assertIn("restart sc-core.service", (self.state / "calls").read_text())
        again = self.run_script()
        self.assertIn("already installed", again.stdout)
        st = self.run_script("status")
        self.assertIn("matches this checkout", st.stdout)
        back = self.run_script("rollback")
        self.assertEqual(back.returncode, 0, back.stdout + back.stderr)
        self.assertEqual(self.dest.read_text(), OLD_HOME)

    def test_puts_old_file_back_when_sc_core_stays_down(self):
        (self.state / "down").touch()
        self.env["SC_HOME_HEALTH_TRIES"] = "2"
        r = self.run_script()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("putting the old home.py back", r.stdout)
        self.assertEqual(self.dest.read_text(), OLD_HOME)


if __name__ == "__main__":
    unittest.main()
