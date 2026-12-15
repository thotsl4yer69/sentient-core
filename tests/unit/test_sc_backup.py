"""deploy/v3/sc-backup.sh in temp directories: encryption, restore, a missing NVMe mount,
SQLite integrity, retention, and never leaving root-owned files beside sc's databases.

The script refuses to run as anyone but root (it copies each database as that database's
owner), so these tests run as root only. CI runs this file under sudo.
"""
from __future__ import annotations

import os
import pwd
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "v3" / "sc-backup.sh"
NEEDED = ("age", "age-keygen", "runuser", "mountpoint", "sha256sum")


def _skip_reason() -> str | None:
    if not sys.platform.startswith("linux"):
        return "Linux only"
    if os.geteuid() != 0:
        return "sc-backup.sh runs as root; run this file with sudo"
    missing = [t for t in NEEDED if shutil.which(t) is None]
    return f"missing tools: {missing}" if missing else None


@unittest.skipIf(_skip_reason(), _skip_reason() or "")
class ScBackupTest(unittest.TestCase):
    OWNER = "nobody"   # stands in for the sc user: not root, so ownership mistakes show

    def setUp(self):
        # /var/tmp, world-traversable: the script copies each database as its owner.
        self.root = Path(tempfile.mkdtemp(prefix="sc-backup-test-", dir="/var/tmp"))
        self.root.chmod(0o755)
        self.state, self.conf, self.units, self.dest = (self.root / n for n in ("state", "conf", "units", "dest"))
        for d in (self.state, self.conf, self.units):
            d.mkdir()
        pw = pwd.getpwnam(self.OWNER)
        os.chown(self.state, pw.pw_uid, pw.pw_gid)
        self.state.chmod(0o700)
        self.identity = self.root / "identity.txt"
        subprocess.run(["age-keygen", "-o", str(self.identity)], check=True, capture_output=True)
        recipient = subprocess.run(["age-keygen", "-y", str(self.identity)], check=True,
                                   capture_output=True, text=True).stdout.strip()
        (self.conf / "backup.recipients").write_text(recipient + "\n")
        (self.conf / "tokens").write_text("jack TOKEN-MARKER-7f3a\n")
        (self.units / "sc.target").write_text("[Unit]\nDescription=test\n")
        self._make_db("sc.db", 500)
        self._make_db("feed.db", 50)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _make_db(self, name: str, rows: int) -> None:
        path = self.state / name
        db = sqlite3.connect(path)
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE memories(id INTEGER PRIMARY KEY, text TEXT)")
        db.executemany("INSERT INTO memories(text) VALUES (?)", [(f"row {i}",) for i in range(rows)])
        db.commit()
        db.close()
        pw = pwd.getpwnam(self.OWNER)
        for f in self.state.glob(name + "*"):
            os.chown(f, pw.pw_uid, pw.pw_gid)

    def _run(self, **env) -> subprocess.CompletedProcess:
        e = dict(os.environ, SC_BACKUP_DIR=str(self.dest), SC_STATE_DIR=str(self.state), SC_CONF_DIR=str(self.conf),
                 SC_UNIT_DIR=str(self.units), SC_BACKUP_RECIPIENTS=str(self.conf / "backup.recipients"),
                 SC_BACKUP_KEEP="14", SC_BACKUP_REQUIRE_MOUNT="")
        e.update({k: str(v) for k, v in env.items()})
        return subprocess.run(["bash", str(SCRIPT)], env=e, capture_output=True, text=True, timeout=120)

    def _archives(self) -> list[Path]:
        return sorted(self.dest.glob("sc-*.tar.age")) if self.dest.exists() else []

    def test_encrypted_and_restorable(self):
        r = self._run()
        self.assertEqual(r.returncode, 0, r.stderr)
        [archive] = self._archives()
        raw = archive.read_bytes()
        self.assertTrue(raw.startswith(b"age-encryption.org/v1"), "the archive is age-encrypted")
        self.assertNotIn(b"TOKEN-MARKER-7f3a", raw, "no plaintext from /etc/sc in the archive")
        self.assertNotIn(b"row 42", raw, "no plaintext rows in the archive")
        sidecar = Path(str(archive) + ".sha256").read_text().split()[0]
        self.assertEqual(sidecar, subprocess.run(["sha256sum", str(archive)], capture_output=True,
                                                 text=True, check=True).stdout.split()[0])

        out = self.root / "restore"
        out.mkdir()
        plain = subprocess.run(["age", "-d", "-i", str(self.identity), str(archive)], check=True,
                               capture_output=True).stdout
        tar = out / "sc.tar"
        tar.write_bytes(plain)
        with tarfile.open(tar) as t:
            t.extractall(out, filter="data") if hasattr(tarfile, "data_filter") else t.extractall(out)
        check = subprocess.run(["sha256sum", "-c", "SHA256SUMS"], cwd=out / "sc", capture_output=True, text=True)
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertIn("TOKEN-MARKER-7f3a", (out / "sc" / "etc-sc" / "tokens").read_text())
        self.assertTrue((out / "sc" / "units" / "sc.target").is_file())
        for name, rows in (("sc.db", 500), ("feed.db", 50)):
            db = sqlite3.connect(out / "sc" / "var-lib-sc" / name)
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(db.execute("SELECT count(*) FROM memories").fetchone()[0], rows)
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "delete", "restored copy is self-contained")
            db.close()

    def test_databases_are_copied_as_their_owner(self):
        """Root opening a live WAL database can create root-owned -wal/-shm files that lock sc-core
        out. Files only linger while another process holds the database, so check the cause instead:
        which user runs the copy. A python3 wrapper on PATH records its uid."""
        shim = self.root / "bin"
        shim.mkdir()
        log = self.root / "uids.log"
        log.touch()
        log.chmod(0o666)
        real = shutil.which("python3")
        (shim / "python3").write_text(f'#!/bin/sh\necho "$(id -u)" >> {log}\nexec {real} "$@"\n')
        (shim / "python3").chmod(0o755)
        shim.chmod(0o755)
        r = self._run(PATH=f"{shim}:{os.environ['PATH']}")
        self.assertEqual(r.returncode, 0, r.stderr)
        uids = log.read_text().split()
        self.assertEqual(uids, [str(pwd.getpwnam(self.OWNER).pw_uid)] * 2, "each database is copied as its owner")
        root_owned = [p.name for p in self.state.iterdir() if p.stat().st_uid == 0]
        self.assertEqual(root_owned, [], "root must never create files beside the owner's databases")

    def test_missing_nvme_mount_writes_nothing(self):
        not_a_mount = self.root / "nvme"
        not_a_mount.mkdir()
        r = self._run(SC_BACKUP_REQUIRE_MOUNT=not_a_mount)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("is not mounted", r.stderr)
        self.assertEqual(self._archives(), [])
        self.assertFalse(self.dest.exists(), "nothing is written to the wrong disk")

    def test_required_mount_that_is_mounted_passes(self):
        r = self._run(SC_BACKUP_REQUIRE_MOUNT="/")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self._archives()), 1)

    def test_corrupt_database_fails_and_writes_nothing(self):
        (self.state / "sc.db").write_bytes(b"this is not a sqlite database" * 100)
        r = self._run()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("SQLite backup of", r.stderr)
        self.assertEqual(self._archives(), [])
        self.assertEqual([p.name for p in self.dest.iterdir() if not p.name.startswith(".")], [])

    def test_no_recipient_refuses_unencrypted(self):
        (self.conf / "backup.recipients").write_text("")
        r = self._run()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("refusing to write an unencrypted backup", r.stderr)
        self.assertEqual(self._archives(), [])

    def test_retention_keeps_the_newest(self):
        for _ in range(3):
            self.assertEqual(self._run(SC_BACKUP_KEEP=2).returncode, 0)
            time.sleep(1.1)  # archive names are per second
        archives = self._archives()
        self.assertEqual(len(archives), 2)
        self.assertEqual(sorted(self.dest.glob("*.sha256")), [Path(str(a) + ".sha256") for a in archives])
        leftovers = [p.name for p in self.dest.iterdir() if p.name.startswith(".")]
        self.assertEqual(leftovers, [], "no work directories or partial files left behind")


if __name__ == "__main__":
    unittest.main()
