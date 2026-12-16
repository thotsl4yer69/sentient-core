"""deploy/v3/cortana-everything.sh in a temp folder with stubbed systemctl, systemd-run and curl.

The point of these tests is the 16 Dec outage: the deploy was started over SSH from a phone, the
session dropped during the eval gate (sc-core stopped), SIGHUP killed the script, and sc-core
stayed down. Whatever ends a run now, sc-core must be running afterwards, with the new harness
switched off unless the eval gate passed, and the run folder must hold a RESULT line.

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
  show) echo 0 ;;                # MainPID of a unit that already finished
  daemon-reload) ;;
esac
exit 0
""",
    "curl": r"""#!/bin/bash
for a in "$@"; do
  case $a in
    */healthz)
      [[ $(cat "$FAKE_STATE/sc-core.service" 2>/dev/null) == active ]] || exit 7
      echo '{"status":"ok","db":"ok","llm":{"ok":true},"harness":{"agent":true,"library":"none"}}'; exit 0 ;;
    */health) echo '{"status":"ok"}'; exit 0 ;;
  esac
done
exit 7
""",
    "runuser": "#!/bin/bash\nexit 0\n",
    "journalctl": "#!/bin/bash\necho journal stub\n",
    # runs the unit's command in the foreground with its --setenv values, like a unit that
    # finishes before systemd-run returns
    "systemd-run": r"""#!/bin/bash
printf '%s\n' "$@" > "$FAKE_STATE/systemd-run.args"
envs=()
while [[ $# -gt 0 && $1 == --* ]]; do
  case $1 in --setenv=*) envs+=("${1#--setenv=}") ;; esac
  shift
done
env "${envs[@]}" "$@" >/dev/null 2>&1
exit 0
""",
}

FAKE_EVAL = r"""#!/bin/bash
echo $$ > "$FAKE_STATE/eval.pid"
echo started > "$FAKE_STATE/eval.started"
case ${FAKE_EVAL_MODE:-pass} in
  pass) echo "gate: PASS"; exit 0 ;;
  fail) echo "gate: FAIL"; exit 1 ;;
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
    missing = [t for t in ("bash", "timeout", "tail", "df", "env") if shutil.which(t) is None]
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
        self.dropin = self.root / "dropin"
        self.drop_off = self.dropin / "61-cortana-harness-off.conf"
        self.env = {
            "PATH": f"{self.bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "HOME": str(self.root),
            "SC_DEPLOY_TEST": "1",
            "SC_DEPLOY_NO_DETACH": "1",
            "SC_PREFIX": str(self.root / "opt"),
            "SC_DB": str(self.root / "var" / "sc.db"),
            "SC_ETC": str(self.root / "etc"),
            "SC_NVME": str(self.root / "nvme"),
            "SC_DROPIN_DIR": str(self.dropin),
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

    def _run_dir(self) -> Path:
        runs = sorted(p for p in self.backups.iterdir() if p.is_dir())
        self.assertEqual(len(runs), 1, runs)
        return runs[0]

    def _result(self) -> str:
        return (self._run_dir() / "RESULT").read_text().strip()

    def _calls(self) -> list[str]:
        f = self.state / "calls"
        return f.read_text().splitlines() if f.exists() else []

    def _start_hanging(self) -> subprocess.Popen:
        log = open(self.root / "out.log", "w")  # noqa: SIM115 (the deploy writes to it after we return)
        self.addCleanup(log.close)
        p = subprocess.Popen(["bash", str(self.script)], env={**self.env, "FAKE_EVAL_MODE": "hang"},
                             stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        self.addCleanup(lambda: p.poll() is None and os.killpg(p.pid, signal.SIGKILL))
        deadline = time.time() + 30
        while not (self.state / "eval.started").exists():
            self.assertIsNone(p.poll(), (self.root / "out.log").read_text())
            self.assertLess(time.time(), deadline, "eval never started")
            time.sleep(0.1)
        time.sleep(0.3)
        self.assertEqual(self._core(), "inactive", "sc-core should be stopped during the eval")
        return p

    def _assert_eval_gone(self) -> None:
        pid = int((self.state / "eval.pid").read_text())
        for _ in range(50):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.1)
        self.fail(f"eval process {pid} still running after the deploy exited")

    # the outage ------------------------------------------------------------
    def test_ssh_hangup_during_eval_restarts_core_with_harness_off(self):
        p = self._start_hanging()
        os.killpg(p.pid, signal.SIGHUP)          # what a dropped SSH session does
        p.wait(timeout=30)
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(self._core(), "active", (self.root / "out.log").read_text())
        self.assertTrue(self.drop_off.exists(), "new harness should be switched off")
        self.assertIn("SC_AGENT=false", self.drop_off.read_text())
        self.assertTrue(self._result().startswith("RESULT: INTERRUPTED"), self._result())
        self.assertIn("signal HUP", self._result())
        self._assert_eval_gone()

    def test_term_to_script_only_stops_eval_and_restarts_core(self):
        # systemctl stop on the unit (KillMode=mixed) sends TERM to the script alone
        p = self._start_hanging()
        os.kill(p.pid, signal.SIGTERM)
        p.wait(timeout=30)
        self.assertEqual(self._core(), "active")
        self.assertTrue(self.drop_off.exists())
        self.assertIn("signal TERM", self._result())
        self._assert_eval_gone()

    # normal endings -----------------------------------------------------------
    def test_eval_pass(self):
        r = self._run()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(self._result().startswith("RESULT: PASS"), self._result())
        self.assertFalse(self.drop_off.exists())
        self.assertEqual(self._core(), "active")
        calls = self._calls()
        self.assertLess(calls.index("stop sc-core.service"),
                        len(calls) - 1 - calls[::-1].index("start sc-core.service"))

    def test_eval_fail_keeps_core_up_with_harness_off(self):
        r = self._run(FAKE_EVAL_MODE="fail")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertTrue(self._result().startswith("RESULT: FAIL (eval gate failed)"), self._result())
        self.assertTrue(self.drop_off.exists())
        self.assertEqual(self._core(), "active")

    def test_eval_timeout_counts_as_not_passed(self):
        r = self._run(FAKE_EVAL_MODE="hang", SC_EVAL_TIMEOUT_S="1")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("timed out", self._result())
        self.assertTrue(self.drop_off.exists())
        self.assertEqual(self._core(), "active")

    def test_dry_run_changes_nothing(self):
        r = self._run("--dry-run")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("systemd unit", r.stdout)
        self.assertFalse(any(c.startswith(("stop", "start", "restart")) for c in self._calls()), self._calls())
        self.assertFalse(self.backups.exists())
        self.assertFalse(self.drop_off.exists())

    # detaching --------------------------------------------------------------
    def test_install_runs_as_a_systemd_unit(self):
        env = dict(self.env)
        del env["SC_DEPLOY_NO_DETACH"]
        r = subprocess.run(["bash", str(self.script)], env=env, capture_output=True, text=True,
                           timeout=60, check=False)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        args = (self.state / "systemd-run.args").read_text().splitlines()
        self.assertTrue(any(a.startswith("--unit=cortana-everything-") for a in args), args)
        self.assertIn("--setenv=SC_DEPLOY_DETACHED=1", args)
        self.assertIn(f"--setenv=SC_PREFIX={self.root / 'opt'}", args)
        self.assertIn("--property=KillMode=mixed", args)
        self.assertIn("safe to close this window", r.stdout)
        self.assertIn("RESULT: PASS", r.stdout)       # followed the unit's log
        self.assertTrue(self._result().startswith("RESULT: PASS"))

    # status / recover ----------------------------------------------------------
    def _old_run(self, log: str) -> Path:
        d = self.backups / "20261216-125300"
        d.mkdir(parents=True)
        (d / "manifest").write_text("stamp=20261216-125300\n")
        (d / "deploy.log").write_text(log)
        return d

    def test_recover_after_cut_off_run(self):
        d = self._old_run("[cortana] 4/5 eval gate: 40 tasks\n")
        (self.state / "sc-core.service").write_text("inactive\n")
        st = self._run("status")
        self.assertIn("RESULT: none", st.stdout)
        self.assertIn("sc-core: inactive", st.stdout)
        r = self._run("recover")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self._core(), "active")
        self.assertTrue(self.drop_off.exists())
        self.assertTrue((d / "RESULT").read_text().startswith("RESULT: INTERRUPTED"))
        self.assertIn("RESULT: INTERRUPTED", self._run("status").stdout)

    def test_recover_leaves_harness_on_after_an_old_pass(self):
        self._old_run("[cortana] final check\nRESULT: PASS. Eval gate passed.\n")
        (self.state / "sc-core.service").write_text("inactive\n")
        r = self._run("recover")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self._core(), "active")
        self.assertFalse(self.drop_off.exists())

    def test_status_with_no_runs(self):
        r = self._run("status")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("no runs yet", r.stdout)


if __name__ == "__main__":
    unittest.main()
