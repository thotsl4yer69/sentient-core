"""deploy/v3/media-move.sh with stubbed ss, systemctl and docker and a fake /proc.

Jack chose on 17 Dec (Melbourne) to move the media stack off the Orin to the ATHENA PC, beside Jellyfin.
The Orin side finds each app by its port (systemd unit or Docker container), stops it, hides it from
the Orin's status, keeps how it was started, and can start it all again. It never deletes files.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "v3" / "media-move.sh"
CID = "ab" * 32
JID = "cd" * 32  # the Orin's own Jellyfin container
PID_C = "ef" * 32  # Prowlarr, published through docker-proxy

SS = r"""#!/bin/bash
# ss -ltn[p]H "sport = :PORT"; without -p, or with $FAKE_STATE/nopid, no users:() part (as for non-root)
port=${2##*:}
out() { if [[ $1 == *p* && ! -f $FAKE_STATE/nopid ]]; then echo "$2"; else echo "${2%% users:*}"; fi; }
flags=$1
case $port in
  9696) out "$flags" 'LISTEN 0 4096 0.0.0.0:9696 0.0.0.0:* users:(("docker-proxy",pid=107,fd=4))' ;;
  8989) out "$flags" 'LISTEN 0 4096 *:8989 *:* users:(("Sonarr",pid=101,fd=3))' ;;
  7878) out "$flags" 'LISTEN 0 4096 *:7878 *:* users:(("Radarr",pid=102,fd=3))' ;;
  9091) out "$flags" 'LISTEN 0 4096 *:9091 *:* users:(("transmission-da",pid=104,fd=3))' ;;
  8097) out "$flags" 'LISTEN 0 4096 *:8097 *:* users:(("python3",pid=105,fd=3))' ;;
  8096) out "$flags" 'LISTEN 0 4096 *:8096 *:* users:(("jellyfin",pid=106,fd=3))' ;;
esac
"""
SYSTEMCTL = r"""#!/bin/bash
echo "systemctl $*" >> "$FAKE_STATE/calls"
now=0; [[ $2 == --now ]] && set -- "$1" "${@:3}"
case $1 in
  is-enabled) cat "$FAKE_STATE/$2.enabled" 2>/dev/null || echo disabled ;;
  enable) echo enabled > "$FAKE_STATE/$2.enabled" ;;
  disable) echo disabled > "$FAKE_STATE/$2.enabled"; echo stopped > "$FAKE_STATE/$2.run" ;;
  start) echo running > "$FAKE_STATE/$2.run" ;;
  cat) [[ $2 == sc-apps.service ]] ;;
  show) echo "{ path=/usr/bin/fake ; }" ;;
esac
exit 0
"""
DOCKER = r"""#!/bin/bash
echo "docker $*" >> "$FAKE_STATE/calls"
case $1 in
  ps) echo "efefefefefef 0.0.0.0:9696->9696/tcp, :::9696->9696/tcp" ;;
  inspect) if [[ $3 == "{{.Id}}" ]]; then [[ $4 == efefefefefef ]] && printf 'ef%.0s' {1..32} && echo
           elif [[ $3 == "{{.Name}}"* ]]; then
             echo "/radarr image lscr.io/linuxserver/radarr, restart unless-stopped, mounts: /mnt/orin-ai/media->/data"
           else cat "$FAKE_STATE/docker.$4.restart"; fi ;;
  update) echo "${2#--restart=}" > "$FAKE_STATE/docker.$3.restart" ;;
  stop) echo stopped > "$FAKE_STATE/docker.$2.run" ;;
  start) echo running > "$FAKE_STATE/docker.$2.run" ;;
esac
"""


@unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("bash"), "Linux with bash only")
class MediaMoveTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="media-test-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.state = self.root / "state"
        self.state.mkdir()
        (self.state / "sonarr.service.enabled").write_text("enabled\n")
        (self.state / "transmission-daemon.service.enabled").write_text("enabled\n")
        (self.state / f"docker.{CID}.restart").write_text("unless-stopped\n")
        (self.state / f"docker.{PID_C}.restart").write_text("always\n")
        bin_ = self.root / "bin"
        bin_.mkdir()
        for name, body in (("ss", SS), ("systemctl", SYSTEMCTL), ("docker", DOCKER)):
            (bin_ / name).write_text(body)
            (bin_ / name).chmod(0o755)
        proc = self.root / "proc"
        for pid, cg in ((101, "0::/system.slice/sonarr.service\n"),
                        (102, f"0::/system.slice/docker-{CID}.scope\n"),
                        (104, "0::/system.slice/transmission-daemon.service\n"),
                        (105, "0::/system.slice/movies.service\n"),
                        (106, f"0::/system.slice/docker-{JID}.scope\n"),
                        (107, "0::/system.slice/docker.service\n")):
            (proc / str(pid)).mkdir(parents=True)
            (proc / str(pid) / "cgroup").write_text(cg)
            (proc / str(pid) / "cmdline").write_text("x")
        self.etc = self.root / "etc"
        self.etc.mkdir()
        (self.etc / "apps.hide").write_text("# moved off the Orin\n")
        media = self.root / "nvme" / "media" / "movies"
        media.mkdir(parents=True)
        (media / "Heat (1995).mkv").write_bytes(b"\0" * 10)
        self.env = {"PATH": f"{bin_}:{os.environ.get('PATH', '/usr/bin:/bin')}", "SC_DEPLOY_TEST": "1",
                    "SC_ETC": str(self.etc), "SC_NVME": str(self.root / "nvme"), "SC_PROC": str(proc),
                    "FAKE_STATE": str(self.state)}

    def _run(self, *args):
        return subprocess.run(["bash", str(SCRIPT), *args], env=self.env, capture_output=True, text=True,
                              timeout=60, check=False)

    def _st(self, name):
        p = self.state / name
        return p.read_text().strip() if p.exists() else ""

    def test_inventory_names_how_each_app_runs(self):
        r = self._run("inventory")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("systemd unit sonarr.service (enabled)", r.stdout)
        self.assertIn("docker container radarr image lscr.io/linuxserver/radarr", r.stdout)
        self.assertRegex(r.stdout, r"Prowlarr\s+:9696\s+docker container")
        self.assertIn("systemd unit movies.service", r.stdout)
        self.assertIn("1 films", r.stdout)
        self.assertFalse((self.state / "calls").exists() and "disable" in (self.state / "calls").read_text())

    def test_dry_run_changes_nothing(self):
        r = self._run("retire", "--dry-run")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("would run: systemctl disable --now sonarr.service", r.stdout)
        self.assertIn("would run: docker stop " + CID, r.stdout)
        self.assertEqual(self._st("sonarr.service.enabled"), "enabled")
        self.assertEqual((self.etc / "apps.hide").read_text(), "# moved off the Orin\n")
        self.assertFalse((self.root / "nvme" / "backups").exists())

    def test_retire_then_rollback(self):
        r = self._run("retire")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self._st("sonarr.service.enabled"), "disabled")
        self.assertEqual(self._st("transmission-daemon.service.enabled"), "disabled")
        self.assertEqual(self._st(f"docker.{CID}.restart"), "no")
        self.assertEqual(self._st(f"docker.{CID}.run"), "stopped")
        hide = (self.etc / "apps.hide").read_text().split()
        self.assertTrue({"sonarr", "radarr", "prowlarr", "transmission"} <= set(hide))
        self.assertNotIn("movies.service", (self.state / "calls").read_text())  # archive untouched
        self.assertNotIn(JID, (self.state / "calls").read_text())  # the Orin's Jellyfin too
        self.assertTrue((self.root / "nvme" / "media" / "movies" / "Heat (1995).mkv").exists())
        self.assertIn("systemctl restart sc-apps.service", (self.state / "calls").read_text())

        u = self._run("rollback")
        self.assertEqual(u.returncode, 0, u.stdout + u.stderr)
        self.assertEqual(self._st("sonarr.service.enabled"), "enabled")
        self.assertEqual(self._st("sonarr.service.run"), "running")
        self.assertEqual(self._st(f"docker.{CID}.restart"), "unless-stopped")
        self.assertEqual(self._st(f"docker.{CID}.run"), "running")
        self.assertEqual((self.etc / "apps.hide").read_text(), "# moved off the Orin\n")

    def test_archive_only_with_the_flag(self):
        r = self._run("retire", "--archive")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("systemctl disable --now movies.service", (self.state / "calls").read_text())
        self.assertNotIn("movies", (self.etc / "apps.hide").read_text().split())
        self.assertNotIn(JID, (self.state / "calls").read_text())  # Jellyfin and the films stay on the Orin
        self.assertNotIn("archive", (self.etc / "apps.hide").read_text().split())  # names with spaces stay whole

    def test_published_port_finds_the_container_not_docker(self):
        # Prowlarr's port is held by docker-proxy (cgroup docker.service); docker ps maps it to the container.
        r = self._run("retire")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        calls = (self.state / "calls").read_text()
        self.assertIn("docker stop " + PID_C, calls)
        self.assertNotIn("docker.service", calls)
        self.assertEqual(self._st(f"docker.{PID_C}.run"), "stopped")
        u = self._run("rollback")
        self.assertEqual(u.returncode, 0, u.stdout + u.stderr)
        self.assertEqual(self._st(f"docker.{PID_C}.run"), "running")
        self.assertEqual(self._st(f"docker.{PID_C}.restart"), "always")

    def test_inventory_without_sudo_says_listening(self):
        (self.state / "nopid").write_text("1")
        r = self._run("inventory")
        self.assertRegex(r.stdout, r"Sonarr\s+:8989\s+listening \(run with sudo")
        self.assertRegex(r.stdout, r"Prowlarr\s+:9696\s+docker container")

    def test_archive_inside_a_bigger_service_is_left_running(self):
        (self.root / "proc" / "105" / "cgroup").write_text("0::/system.slice/operator-console.service\n")
        r = self._run("retire", "--archive")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("does more than films: left running", r.stdout + r.stderr)
        self.assertNotIn("operator-console", (self.state / "calls").read_text())


if __name__ == "__main__":
    unittest.main()
