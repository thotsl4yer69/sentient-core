"""deploy/v3/library-no-blackbox.sh in a temp folder with stubbed systemctl and curl.

Jack asked on 16 Dec to keep BLACKBOX separate from Cortana. The script takes BLACKBOX's vault out of
sc-core's library drop-in and deletes its passages from the library index, keeps a backup, and can put
it all back.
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

SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "v3" / "library-no-blackbox.sh"

SYSTEMCTL = r"""#!/bin/bash
echo "$*" >> "$FAKE_STATE/calls"
case $1 in
  start|restart) echo active > "$FAKE_STATE/sc-core.service" ;;
  stop) echo inactive > "$FAKE_STATE/sc-core.service" ;;
  show) echo "" ;;
esac
exit 0
"""
CURL = r"""#!/bin/bash
[[ $(cat "$FAKE_STATE/sc-core.service" 2>/dev/null) == active ]] || exit 7
echo '{"status":"ok","db":"ok","harness":{"library":"vault (1 passages)"}}'
"""


@unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("bash"), "Linux with bash only")
class LibraryNoBlackboxTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="libfix-test-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.state = self.root / "state"
        self.state.mkdir()
        (self.state / "sc-core.service").write_text("active\n")
        bin_ = self.root / "bin"
        bin_.mkdir()
        for name, body in (("systemctl", SYSTEMCTL), ("curl", CURL)):
            (bin_ / name).write_text(body)
            (bin_ / name).chmod(0o755)
        venv = self.root / "opt" / "venv" / "bin"
        venv.mkdir(parents=True)
        (venv / "python").symlink_to(sys.executable)
        self.drop = self.root / "dropin" / "60-cortana-library.conf"
        self.drop.parent.mkdir()
        lib, bb = "/mnt/orin-ai/library", "/mnt/orin-ai/blackbox/vault"
        self.original = ("# written by deploy/v3/cortana-everything.sh: Cortana offline library\n[Service]\n"
                         f'Environment="SC_KNOWLEDGE_DIRS={lib},{bb}"\n'
                         f'Environment="SC_KNOWLEDGE_ZIMS={bb}/wiki.zim"\n'
                         'Environment="SC_KIWIX_URL="\n')
        self.drop.write_text(self.original)
        self.kdb = self.root / "var" / "knowledge.db"
        self.kdb.parent.mkdir()
        db = sqlite3.connect(self.kdb)
        db.executescript("""
            CREATE TABLE files (path TEXT PRIMARY KEY, mtime REAL, size INTEGER, title TEXT, indexed REAL);
            CREATE TABLE passages (id INTEGER PRIMARY KEY, path TEXT, title TEXT, text TEXT);
            CREATE VIRTUAL TABLE passages_fts USING fts5(title, text);""")
        for i, (path, text) in enumerate([(f"{lib}/kettle.md", "descale the kettle"),
                                          (f"{bb}/a.md", "lighthouse list"), (f"{bb}/b.md", "radio log")], 1):
            db.execute("INSERT INTO files VALUES (?, 0, 0, 't', 0)", (path,))
            db.execute("INSERT INTO passages VALUES (?, ?, 't', ?)", (i, path, text))
            db.execute("INSERT INTO passages_fts(rowid, title, text) VALUES (?, 't', ?)", (i, text))
        db.commit()
        db.close()
        self.env = {"PATH": f"{bin_}:{os.environ.get('PATH', '/usr/bin:/bin')}", "HOME": str(self.root),
                    "SC_DEPLOY_TEST": "1", "SC_PREFIX": str(self.root / "opt"), "SC_DB": str(self.kdb.with_name("sc.db")),
                    "SC_ETC": str(self.root / "etc"), "SC_NVME": str(self.root / "nvme"),
                    "SC_DROPIN_DIR": str(self.drop.parent), "SC_HEALTH_WAIT_S": "6", "FAKE_STATE": str(self.state)}

    def _run(self, *args):
        return subprocess.run(["bash", str(SCRIPT), *args], env=self.env, capture_output=True, text=True,
                              timeout=60, check=False)

    def _rows(self, where="1"):
        db = sqlite3.connect(self.kdb)
        try:
            return db.execute(f"SELECT COUNT(*) FROM passages WHERE {where}").fetchone()[0]
        finally:
            db.close()

    def test_dry_run_changes_nothing(self):
        r = self._run("--dry-run")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("would delete 2 BLACKBOX passage(s)", r.stdout)
        self.assertEqual(self.drop.read_text(), self.original)
        self.assertEqual(self._rows(), 3)

    def test_removes_vault_from_dropin_and_index_then_undo_puts_it_back(self):
        r = self._run()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        text = self.drop.read_text()
        self.assertNotIn("blackbox", text.lower())
        self.assertIn('SC_KNOWLEDGE_DIRS=/mnt/orin-ai/library"', text)
        self.assertIn('SC_KNOWLEDGE_ZIMS="', text)
        self.assertEqual(self._rows("lower(path) LIKE '%blackbox%'"), 0)
        self.assertEqual(self._rows(), 1)
        db = sqlite3.connect(self.kdb)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM passages_fts WHERE passages_fts MATCH 'lighthouse'")
                         .fetchone()[0], 0)
        db.close()
        self.assertIn("BLACKBOX passages left in Cortana's index: 0", r.stdout)
        self.assertEqual((self.state / "sc-core.service").read_text().strip(), "active")
        again = self._run()
        self.assertIn("already out", again.stdout)

        u = self._run("undo")
        self.assertEqual(u.returncode, 0, u.stdout + u.stderr)
        self.assertEqual(self.drop.read_text(), self.original)
        self.assertEqual(self._rows(), 3)
        self.assertEqual((self.state / "sc-core.service").read_text().strip(), "active")


if __name__ == "__main__":
    unittest.main()
