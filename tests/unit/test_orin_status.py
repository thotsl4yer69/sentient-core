"""tools/orin_status.py against a temp checkout, a fake installed package and a stubbed systemctl.

The report must name the commit that is really installed (not the checkout's HEAD), list hand-edited
files, read deploy results, flag a core service that is down, and open the database read-only.
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOL = Path(__file__).resolve().parents[2] / "tools" / "orin_status.py"

SYSTEMCTL = r"""#!/bin/bash
unit=${@: -1}
case $1 in
  is-active) [[ $unit == sc-stt.service || $unit == sc-voice.service ]] && { echo inactive; exit 3; }; echo active ;;
  is-enabled) echo enabled ;;
  show) case $3 in
          MemoryCurrent) [[ $unit == sc-core.service ]] && echo 524288000 || echo "[not set]" ;;
          *) echo "SC_LLM_MEMORY=3300m SC_OTHER=1" ;;
        esac ;;
esac
"""


def git(repo: Path, *args: str) -> str:
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
               GIT_COMMITTER_EMAIL="t@t", GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null")
    return subprocess.run(["git", *args], cwd=repo, env=env, check=True, capture_output=True,
                          text=True).stdout.strip()


@unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("git"), "Linux with git only")
class OrinStatusTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="orin-status-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        repo = self.root / "repo"
        (repo / "sc").mkdir(parents=True)
        git(repo, "init", "-q", "-b", "main")
        (repo / "sc" / "__init__.py").write_text("")
        (repo / "sc" / "apps.py").write_text("V = 1\n")
        (repo / "sc" / "agent.py").write_text("A = 1\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "first build")
        self.first = git(repo, "rev-parse", "--short=7", "HEAD")
        (repo / "sc" / "apps.py").write_text("V = 2\n")
        git(repo, "commit", "-qam", "second build")
        self.repo = repo
        # Installed = the first commit, with agent.py hand-edited on the Orin.
        pkg = self.root / "site" / "sc"
        pkg.mkdir(parents=True)
        (pkg / "__init__.py").write_text("")
        (pkg / "apps.py").write_text("V = 1\n")
        (pkg / "agent.py").write_text("A = 1  # hot fix\n")
        (pkg / "__pycache__").mkdir()
        (pkg / "__pycache__" / "apps.cpython-310.pyc").write_bytes(b"x")
        self.pkg = pkg
        backups = self.root / "backups"
        run = backups / "cortana-everything" / "20261216-223218"
        run.mkdir(parents=True)
        (run / "deploy.log").write_text("step 1\n\x1b[1mRESULT: PASS\x1b[0m\n")
        (backups / "orin-models" / "reports").mkdir(parents=True)  # not a run folder
        self.backups = backups
        db = self.root / "sc.db"
        con = sqlite3.connect(db)
        con.executescript("CREATE TABLE facts(x); CREATE TABLE request_watches(x); CREATE TABLE timers(x);")
        con.close()
        self.db = db
        units = self.root / "units"
        units.mkdir()
        for u in ("sc-core", "sc-stt", "sc-voice", "sc-oracle"):
            (units / f"{u}.service").write_text("[Service]\n")
        self.units = units
        bin_ = self.root / "bin"
        bin_.mkdir()
        (bin_ / "systemctl").write_text(SYSTEMCTL)
        (bin_ / "systemctl").chmod(0o755)
        (bin_ / "docker").write_text('#!/bin/bash\nprintf "sc-llm\\t2.8GiB / 3.223GiB\\nradarr\\t312.5MiB / 7.4GiB\\n"\n')
        (bin_ / "docker").chmod(0o755)
        proc = self.root / "proc"
        for pid, name, kb, cg in (("101", "gnome-shell", 400000, "0::/user.slice/user-1000.slice"),
                                  ("102", "Xorg", 120000, "0::/user.slice"),
                                  ("103", "python3", 900000, "0::/system.slice/sc-core.service"),
                                  ("104", "Sonarr", 250000, "0::/system.slice/sonarr.service")):
            (proc / pid).mkdir(parents=True)
            (proc / pid / "status").write_text(f"Name:\t{name}\nVmRSS:\t   {kb} kB\n")
            (proc / pid / "cgroup").write_text(cg + "\n")
        self.proc = proc
        self.bin = bin_

    def report(self) -> str:
        env = dict(os.environ, SC_REPO=str(self.repo), SC_PKG_DIR=str(self.pkg), SC_BACKUPS=str(self.backups),
                   SC_DB=str(self.db), SC_UNIT_DIR=str(self.units), SC_ETC=str(self.root / "etc"),
                   SC_HA_URL="http://127.0.0.1:1/", SC_HEALTH_URL="http://127.0.0.1:1/healthz",
                   SC_WIFI_IF="nope0", SC_PROC=str(self.proc), PATH=f"{self.bin}:{os.environ['PATH']}")
        r = subprocess.run([sys.executable, str(TOOL)], check=False, env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def test_names_the_installed_commit_not_head(self):
        out = self.report()
        self.assertIn(f"closest commit: {self.first}", out)
        self.assertIn("first build", out)
        self.assertIn("(2 of 3 files identical)", out)
        self.assertIn("sc/agent.py", out)  # the hand edit
        self.assertNotIn("__pycache__", out)
        self.assertIn("the checkout's HEAD is NOT what is installed", out)
        self.assertIn(f"SUMMARY: installed {self.first} (with differences)", out)

    def test_deploys_services_db(self):
        out = self.report()
        self.assertIn("cortana-everything: last run", out)
        self.assertIn("RESULT: PASS", out)
        self.assertNotIn("\x1b[", out)
        self.assertNotIn("reports", out)
        self.assertIn("sc-stt ", out)
        self.assertIn("<- should be running", out)
        self.assertIn("(waits for a USB sound card)", out)
        self.assertIn("sc-oracle", out)  # found from the unit folder
        self.assertIn("DOWN: sc-stt is inactive", out)
        self.assertIn("sc-llm memory cap: 3300m", out)
        self.assertIn("Cortana task tables 2 of 7", out)
        self.assertIn("not created yet: pending_actions", out)
        self.assertIn("Home Assistant http://127.0.0.1:1/: no answer", out)
        self.assertIn("Cortana health: no answer", out)

    def test_ram_per_service(self):
        out = self.report()
        sec = out.split("-- RAM per service, largest first", 1)[1].split("-- ", 1)[0]
        lines = [ln.strip() for ln in sec.strip().splitlines()]
        self.assertTrue(lines[0].endswith("sc-llm (container)"), lines)
        self.assertIn("2,867 MB  sc-llm (container)", lines[0])
        self.assertTrue(any(ln.endswith("sc-core (unit)") and "500 MB" in ln for ln in lines), lines)
        self.assertTrue(any(ln.endswith("gnome-shell (program)") for ln in lines), lines)
        self.assertTrue(any(ln.endswith("Sonarr (program)") for ln in lines), lines)
        self.assertFalse(any("python3" in ln for ln in lines), lines)  # counted under its unit already
        self.assertTrue(any(ln.endswith("radarr (container)") for ln in lines), lines)

    def test_read_only(self):
        before = self.db.read_bytes()
        head = git(self.repo, "rev-parse", "HEAD")
        self.report()
        self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")

    def test_exact_match(self):
        (self.pkg / "agent.py").write_text("A = 1\n")
        out = self.report()
        self.assertIn("(3 of 3 files identical)", out)
        self.assertNotIn("files that differ", out)
        self.assertIn(f"SUMMARY: installed {self.first},", out)


if __name__ == "__main__":
    unittest.main()
