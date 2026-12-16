"""deploy/v3/cortana-everything.sh in a temp folder with stubbed systemctl and curl.

The point of these tests is the 16 Dec outage: the deploy was started over SSH from a phone, the
session dropped during the eval gate (sc-core stopped), SIGHUP killed the script, and sc-core
stayed down. Now a dropped connection must not stop the run, a kill during the eval must roll
back promptly with sc-core running, and a half-finished run must be undone before the next one.

Runs as a normal user: SC_DEPLOY_TEST=1 lets the script skip its root check, and every path it
touches is pointed into the temp folder.
"""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "v3" / "cortana-everything.sh"

STUBS = {
    # sc-core and friends: state kept as one file per unit
    "systemctl": r"""#!/bin/bash
echo "$*" >> "$FAKE_STATE/calls"
cmd=$1; shift
q=0; [[ ${1:-} == -q ]] && { q=1; shift; }
case $cmd in
  is-active)
    if [[ -f $FAKE_STATE/$1 && $(cat "$FAKE_STATE/$1") == active ]]; then (( q )) || echo active; exit 0; fi
    (( q )) || echo inactive; exit 3 ;;
  start|restart) echo active > "$FAKE_STATE/$1" ;;
  stop) echo inactive > "$FAKE_STATE/$1" ;;
  cat) exit 1 ;;                 # sc-avatar isn't installed
  daemon-reload) ;;
esac
exit 0
""",
    "curl": r"""#!/bin/bash
for a in "$@"; do
  case $a in
    */healthz)
      [[ $(cat "$FAKE_STATE/sc-core.service" 2>/dev/null) == active ]] || exit 7
      echo '{"status":"ok","db":"ok","llm":{"ok":true},"harness":{"agent":true,"library":"none"},"ungrounded_replies":0}'; exit 0 ;;
    */health) echo '{"status":"ok"}'; exit 0 ;;
  esac
done
exit 7
""",
    "runuser": "#!/bin/bash\nexit 0\n",
    "journalctl": "#!/bin/bash\necho journal stub\n",
}

FAKE_EVAL = r"""#!/bin/bash
echo $$ > "$FAKE_STATE/eval.pid"
echo started > "$FAKE_STATE/eval.started"
case ${FAKE_EVAL_MODE:-pass} in
  pass) echo "gate: PASS"; exit 0 ;;
  fail) echo "gate: FAIL"; exit 1 ;;
  honesty) echo "EVAL GATE: FAIL: memory honesty failed: dont-know-gp (2/3)"; exit 3 ;;
  slow) sleep 3; echo "gate: PASS"; exit 0 ;;
  hang) exec sleep 60 ;;
esac
"""

PURGE = r"""#!/bin/bash
case ${1:-} in
  check|rollback) exit 0 ;;
  --dry-run) echo "would purge"; exit 0 ;;
esac
systemctl restart sc-core.service
"""


def _skip_reason() -> str | None:
    if not sys.platform.startswith("linux"):
        return "Linux only"
    missing = [t for t in ("bash", "timeout", "tail", "df", "setsid", "nohup") if shutil.which(t) is None]
    return f"missing tools: {missing}" if missing else None


@unittest.skipIf(_skip_reason(), _skip_reason() or "")
class CortanaEverythingTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="cortana-everything-test-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        repo = self.root / "repo"
        (repo / "deploy" / "v3").mkdir(parents=True)
        shutil.copy(SCRIPT, repo / "deploy" / "v3" / "cortana-everything.sh")
        self._write(repo / "deploy" / "v3" / "cortana-purge.sh", PURGE)
        self._write(repo / "deploy" / "v3" / "athena-update.sh", "#!/bin/bash\nexit 0\n")
        for f in ("sc/harness.py", "sc/evals.py", "tools/sc_mind_purge.py"):
            (repo / f).parent.mkdir(parents=True, exist_ok=True)
            (repo / f).write_text("")
        self.script = repo / "deploy" / "v3" / "cortana-everything.sh"

        self.state = self.root / "state"
        self.state.mkdir()
        (self.state / "sc-core.service").write_text("active\n")
        self.bin = self.root / "bin"
        self.bin.mkdir()
        for name, body in STUBS.items():
            self._write(self.bin / name, body)
        self._write(self.root / "fake-eval.sh", FAKE_EVAL)
        venv_bin = self.root / "opt" / "venv" / "bin"
        venv_bin.mkdir(parents=True)
        self._write(venv_bin / "python", f"""#!/bin/bash
for a in "$@"; do [[ $a == sc.evals ]] && exec bash "{self.root}/fake-eval.sh"; done
exec "{sys.executable}" "$@"
""")
        (self.root / "nvme").mkdir()
        self.backups = self.root / "nvme" / "backups" / "cortana-everything"
        self.drop_off = self.root / "dropin" / "61-cortana-harness-off.conf"
        self.env = {
            "PATH": f"{self.bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "HOME": str(self.root),
            "SC_DEPLOY_TEST": "1",
            "SC_EVERYTHING_DETACHED": "1",     # run in the foreground unless a test says otherwise
            "SC_PREFIX": str(self.root / "opt"),
            "SC_DB": str(self.root / "var" / "sc.db"),
            "SC_ETC": str(self.root / "etc"),
            "SC_NVME": str(self.root / "nvme"),
            "SC_DROPIN_DIR": str(self.root / "dropin"),
            "SC_HEALTH_WAIT_S": "6",
            "SC_MIN_FREE_KB": "1",
            "FAKE_STATE": str(self.state),
            "FAKE_EVAL_MODE": "pass",
        }

    # helpers ------------------------------------------------------------------
    @staticmethod
    def _write(path: Path, body: str) -> None:
        path.write_text(body)
        path.chmod(0o755)

    def _run(self, *args: str, **env: str) -> subprocess.CompletedProcess:
        return subprocess.run(["bash", str(self.script), *args], env={**self.env, **env},
                              capture_output=True, text=True, timeout=60, check=False)

    def _core(self) -> str:
        return (self.state / "sc-core.service").read_text().strip()

    def _runs(self) -> list[Path]:
        if not self.backups.exists():
            return []
        return sorted(p for p in self.backups.iterdir() if p.is_dir() and p.name.startswith("2"))

    def _run_dir(self) -> Path:
        runs = self._runs()
        self.assertEqual(len(runs), 1, runs)
        return runs[0]

    def _calls(self) -> list[str]:
        f = self.state / "calls"
        return f.read_text().splitlines() if f.exists() else []

    def _start(self, mode: str, **env: str) -> subprocess.Popen:
        log = open(self.root / "out.log", "w")  # noqa: SIM115 (the deploy writes to it after we return)
        self.addCleanup(log.close)
        p = subprocess.Popen(["bash", str(self.script)], env={**self.env, "FAKE_EVAL_MODE": mode, **env},
                             stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        self.addCleanup(lambda: p.poll() is None and os.killpg(p.pid, signal.SIGKILL))
        deadline = time.time() + 30
        while not (self.state / "eval.started").exists():
            self.assertLess(time.time(), deadline, (self.root / "out.log").read_text())
            time.sleep(0.1)
        time.sleep(0.3)
        self.assertEqual(self._core(), "inactive", "sc-core should be stopped during the eval")
        return p

    def _assert_gone(self, pid: int) -> None:
        for _ in range(50):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.1)
        self.fail(f"process {pid} still running")

    # the outage ------------------------------------------------------------
    def test_dropped_ssh_session_does_not_stop_the_run(self):
        env = {k: v for k, v in self.env.items() if k != "SC_EVERYTHING_DETACHED"}
        self.env = env
        p = self._start("slow")
        os.killpg(p.pid, signal.SIGHUP)          # what a dropped SSH session does to the window
        p.wait(timeout=10)
        deadline = time.time() + 30
        while not self._runs() or not (self._run_dir() / "finished").exists():
            self.assertLess(time.time(), deadline, "the detached run never finished")
            time.sleep(0.2)
        run = self._run_dir()
        self.assertFalse((run / "rolled-back").exists())
        self.assertIn("RESULT: PASS", (run / "deploy.log").read_text())
        self.assertEqual(self._core(), "active")
        self.assertTrue((self.backups / "latest.log").exists())

    def test_kill_during_eval_rolls_back_promptly_with_core_running(self):
        p = self._start("hang")
        t0 = time.time()
        os.kill(p.pid, signal.SIGTERM)
        p.wait(timeout=20)
        self.assertLess(time.time() - t0, 15, "the trap waited for the eval to finish")
        self.assertNotEqual(p.returncode, 0)
        run = self._run_dir()
        self.assertTrue((run / "rolled-back").exists())
        self.assertIn("stopped by a signal", (run / "deploy.log").read_text())
        self.assertEqual(self._core(), "active")
        self.assertFalse(self.drop_off.exists())
        self._assert_gone(int((self.state / "eval.pid").read_text()))

    # normal endings -----------------------------------------------------------
    def test_eval_pass(self):
        r = self._run()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("RESULT: PASS", r.stdout)
        self.assertTrue((self._run_dir() / "finished").exists())
        self.assertFalse(self.drop_off.exists())
        self.assertEqual(self._core(), "active")
        calls = self._calls()
        self.assertLess(calls.index("stop sc-core.service"),
                        len(calls) - 1 - calls[::-1].index("start sc-core.service"))

    def test_blackbox_vault_is_never_added_to_the_library(self):
        nvme = self.root / "nvme"
        for d in ("blackbox/vault", "BLACKBOX/Vault", "notes"):
            (nvme / d).mkdir(parents=True)
        (nvme / "vault-link").symlink_to(nvme / "blackbox" / "vault")
        r = self._run(SC_LIBRARY_DIRS=f"{nvme / 'vault-link'}:{nvme / 'BLACKBOX' / 'Vault'}")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        line = next(x for x in (self.root / "dropin" / "60-cortana-library.conf").read_text().splitlines()
                    if "SC_KNOWLEDGE_DIRS" in x)
        self.assertNotIn("blackbox", line.lower())
        self.assertIn(str(nvme / "library"), line)
        self.assertIn(str(nvme / "notes"), line)
        self.assertIn("BLACKBOX stays separate", r.stderr)

    def test_eval_fail_keeps_core_up_with_harness_off(self):
        r = self._run(FAKE_EVAL_MODE="fail")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("RESULT: FAIL (eval gate failed)", r.stdout)
        self.assertTrue(self.drop_off.exists())
        self.assertIn("SC_AGENT=false", self.drop_off.read_text())
        self.assertTrue((self._run_dir() / "finished").exists())
        self.assertEqual(self._core(), "active")

    def test_memory_honesty_miss_keeps_the_harness_and_says_which(self):
        r = self._run(FAKE_EVAL_MODE="honesty")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("RESULT: PASS. Eval gate passed, but memory honesty missed: dont-know-gp (2/3)", r.stdout)
        self.assertIn("memory gate on", r.stdout)
        self.assertFalse(self.drop_off.exists())
        self.assertEqual(self._core(), "active")

    def test_eval_timeout_counts_as_not_passed(self):
        r = self._run(FAKE_EVAL_MODE="hang", SC_EVAL_TIMEOUT_S="1")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("timed out", r.stdout + r.stderr)
        self.assertTrue(self.drop_off.exists())
        self.assertEqual(self._core(), "active")

    def test_dry_run_changes_nothing(self):
        r = self._run("--dry-run")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(any(c.startswith(("stop", "start", "restart")) for c in self._calls()), self._calls())
        self.assertEqual(self._runs(), [])
        self.assertFalse(self.drop_off.exists())

    # a half-finished run ---------------------------------------------------------
    def test_unfinished_run_must_be_undone_first(self):
        d = self.backups / "20261216-125300"
        d.mkdir(parents=True)
        (d / "manifest").write_text("stamp=20261216-125300\n")
        (d / "deploy.log").write_text("[cortana] 4/5 eval gate: 40 tasks\n")
        (self.state / "sc-core.service").write_text("inactive\n")
        r = self._run()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("didn't finish", r.stderr)
        self.assertEqual(self._runs(), [d], "no new run should start")
        r = self._run("rollback")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue((d / "rolled-back").exists())
        self.assertEqual(self._core(), "active")
        r = self._run()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_old_run_that_reached_a_result_does_not_block(self):
        d = self.backups / "20261216-125300"
        d.mkdir(parents=True)
        (d / "manifest").write_text("stamp=20261216-125300\n")
        (d / "deploy.log").write_text("RESULT: PASS. Eval gate passed.\n")
        r = self._run()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
