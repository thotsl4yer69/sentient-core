"""deploy/v3/orin-models.sh in temp folders: a fake llama-server, stubbed systemctl, docker and sc-model.

Jack asked on 16 Dec for newer Hugging Face models and NVIDIA's Jetson skills. The script fetches pinned
models and lists them for sc-model (never switching the default), benchmarks them and puts the loaded
model back, tries NVIDIA's --no-mmap advice and keeps it only when it measurably helps, and undoes.
"""
from __future__ import annotations

import hashlib
import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "deploy" / "v3" / "orin-models.sh"

SYSTEMCTL = r"""#!/bin/bash
echo "systemctl $*" >> "$FAKE_STATE/calls"
exit 0
"""
# docker stats: sc-llm uses less memory when llm.env has --no-mmap (FAKE_TUNE_GAIN=1), else the same.
DOCKER = r"""#!/bin/bash
if [[ $1 == stats ]]; then
  if [[ ${FAKE_TUNE_GAIN:-0} == 1 ]] && grep -q -- --no-mmap "$SC_LLM_ENV"; then echo "1.2GiB / 3.22GiB"
  else echo "2.9GiB / 3.22GiB"; fi
fi
exit 0
"""
# sc-model: the loaded id is in $FAKE_STATE/current; list prints the real format.
SC_MODEL = r"""#!/bin/bash
cur=$(cat "$FAKE_STATE/current")
case ${1:-list} in
  current) echo "$cur" ;;
  use) echo "use $2" >> "$FAKE_STATE/calls"
       if [[ $2 == broken ]]; then exit 1; fi
       echo "$2" > "$FAKE_STATE/current" ;;
  list|"") while read -r id file ctx label; do
            [[ -z $id || $id == \#* ]] && continue
            m=" "; [[ $id == "$cur" ]] && m="*"
            if [[ -f $SC_MODELS_DIR/$file ]]; then s="1 MB"; else s=MISSING; fi
            printf '%s %-18s %-9s ctx %-5s %s\n' "$m" "$id" "$s" "$ctx" "$label"
          done < "$SC_MODELS_CONF" ;;
esac
"""


class FakeLlama(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, payload):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._send(200, {"status": "ok"}) if self.path == "/health" else self._send(404, {})

    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        timings = {"predicted_per_second": 14.5, "prompt_ms": 210.0, "predicted_n": 12}
        if req.get("tools"):
            msg = {"role": "assistant", "content": None, "tool_calls": [{"type": "function", "id": "1", "function": {
                "name": "set_light", "arguments": json.dumps({"room": "lounge", "state": "off"})}}]}
        else:
            msg = {"role": "assistant", "content": "Water boils at 100 °C at sea level."}
        self._send(200, {"choices": [{"message": msg}], "timings": timings})


@unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("bash") and shutil.which("curl"),
                     "Linux with bash and curl only")
class OrinModelsTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="orin-models-test-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeLlama)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.state = self.root / "state"
        self.state.mkdir()
        (self.state / "current").write_text("huihui-qwen3-4b\n")
        bin_ = self.root / "bin"
        bin_.mkdir()
        for name, body in (("systemctl", SYSTEMCTL), ("docker", DOCKER), ("sc-model", SC_MODEL)):
            (bin_ / name).write_text(body)
            (bin_ / name).chmod(0o755)
        self.etc = self.root / "etc"
        self.etc.mkdir()
        self.models = self.root / "opt-models"
        self.models.mkdir()
        self.nvme = self.root / "nvme"
        (self.models / "Huihui-Qwen3-4B-Instruct-2507-abliterated-Q4_K_M.gguf").write_bytes(b"GGUF" + b"\0" * 64)
        self.conf = self.etc / "models.conf"
        self.conf_text = ("# test\nhuihui-qwen3-4b    Huihui-Qwen3-4B-Instruct-2507-abliterated-Q4_K_M.gguf  4096  "
                          "Qwen3 4B Instruct (default)\n")
        self.conf.write_text(self.conf_text)
        self.env_file = self.etc / "llm.env"
        self.env_text = ("SC_LLM_IMAGE=img\nSC_LLM_MODEL_FILE=Huihui-Qwen3-4B-Instruct-2507-abliterated-Q4_K_M.gguf\n"
                         "SC_LLM_CTX=4096\nSC_LLM_MEMORY=3300m\n"
                         "SC_LLM_EXTRA=--flash-attn on --cache-type-k q8_0 --cache-type-v q8_0\n")
        self.env_file.write_text(self.env_text)
        # Two "models" served over file:// with real sha256 pins, and their models.conf.example lines.
        src = self.root / "hub"
        src.mkdir()
        self.blobs = {"qwen35-4b": b"GGUF" + os.urandom(4096), "qwen35-4b-uncensored": b"GGUF" + os.urandom(2048)}
        self.files = {"qwen35-4b": "Qwen3.5-4B-Q4_K_M.gguf",
                      "qwen35-4b-uncensored": "Qwen3.5-4B-Uncensored-HauhauCS-Aggressive-Q4_K_M.gguf"}
        pins = ["# test pins"]
        for mid, blob in self.blobs.items():
            (src / self.files[mid]).write_bytes(blob)
            pins.append(f"{mid} {self.files[mid]} {len(blob)} {hashlib.sha256(blob).hexdigest()} "
                        f"file://{src / self.files[mid]}")
        self.pins = self.root / "models.pins"
        self.pins.write_text("\n".join(pins) + "\n")
        self.env = {
            "PATH": f"{bin_}:{os.environ.get('PATH', '/usr/bin:/bin')}", "HOME": str(self.root),
            "SC_DEPLOY_TEST": "1", "SC_ETC": str(self.etc), "SC_MODELS_CONF": str(self.conf),
            "SC_LLM_ENV": str(self.env_file), "SC_MODELS_DIR": str(self.models), "SC_NVME": str(self.nvme),
            "SC_MODELS_PINS": str(self.pins), "SC_LLM_URL": f"http://127.0.0.1:{self.server.server_port}",
            "SC_LLM_WAIT_S": "6", "SC_SETTLE_S": "0", "SC_SPARE_BYTES": "0", "FAKE_STATE": str(self.state),
            "SC_NVIDIA_SKILLS": str(self.root / "no-skills"),
        }

    def _run(self, *args, **extra_env):
        return subprocess.run(["bash", str(SCRIPT), *args], env={**self.env, **extra_env}, capture_output=True,
                              text=True, timeout=120, check=False)

    def _backups(self):
        b = self.nvme / "backups" / "orin-models"
        return sorted(p for p in b.iterdir() if p.name.startswith("2") and not p.name.endswith(".undone")) \
            if b.exists() else []

    def test_dry_run_changes_nothing(self):
        r = self._run("--dry-run", "add")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("would download qwen35-4b", r.stdout)
        self.assertIn("would add to", r.stdout)
        self.assertEqual(self.conf.read_text(), self.conf_text)
        self.assertEqual(sorted(p.name for p in self.models.iterdir()),
                         ["Huihui-Qwen3-4B-Instruct-2507-abliterated-Q4_K_M.gguf"])
        self.assertFalse(self.nvme.exists())

    def test_add_fetches_lists_and_keeps_the_default(self):
        r = self._run("add")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for mid, blob in self.blobs.items():
            dest = self.models / self.files[mid]
            store = self.nvme / "models" / "gguf" / self.files[mid]
            self.assertEqual(dest.read_bytes(), blob)
            self.assertEqual(dest.stat().st_ino, store.stat().st_ino, "should be a hardlink from the NVMe store")
        ids = [ln.split()[0] for ln in self.conf.read_text().splitlines() if ln and not ln.startswith("#")]
        self.assertEqual(ids, ["huihui-qwen3-4b", "qwen35-4b", "qwen35-4b-uncensored"])
        self.assertIn("Qwen3.5 4B Uncensored", self.conf.read_text())  # label from models.conf.example
        self.assertEqual(self.env_file.read_text(), self.env_text, "the loaded model must not change")
        self.assertNotIn("use ", (self.state / "calls").read_text() if (self.state / "calls").exists() else "")
        again = self._run("add")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertIn("already in", again.stdout)
        self.assertEqual(len(ids), len([ln for ln in self.conf.read_text().splitlines()
                                        if ln and not ln.startswith("#")]))

    def test_wrong_sha_is_never_kept(self):
        text = self.pins.read_text().splitlines()
        parts = text[1].split()
        parts[3] = "a" * 64
        text[1] = " ".join(parts)
        self.pins.write_text("\n".join(text) + "\n")
        r = self._run("add", "qwen35-4b")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("sha256 doesn't match", r.stderr)
        self.assertFalse((self.models / self.files["qwen35-4b"]).exists())
        self.assertEqual(list((self.nvme / "models" / "gguf").iterdir()), [])
        self.assertEqual(self.conf.read_text(), self.conf_text)

    def test_undo_removes_what_add_made(self):
        self.assertEqual(self._run("add").returncode, 0)
        r = self._run("undo")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.conf.read_text(), self.conf_text)
        self.assertEqual(sorted(p.name for p in self.models.iterdir()),
                         ["Huihui-Qwen3-4B-Instruct-2507-abliterated-Q4_K_M.gguf"])
        self.assertEqual(list((self.nvme / "models" / "gguf").iterdir()), [])
        self.assertEqual(self._backups(), [])

    def test_undo_refuses_while_a_new_model_is_loaded(self):
        self.assertEqual(self._run("add").returncode, 0)
        self.env_file.write_text(self.env_text.replace(
            "Huihui-Qwen3-4B-Instruct-2507-abliterated-Q4_K_M.gguf", self.files["qwen35-4b"]))
        r = self._run("undo")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("switch back first", r.stderr)
        self.assertTrue((self.models / self.files["qwen35-4b"]).exists())

    def test_bench_times_each_model_and_puts_the_default_back(self):
        self.assertEqual(self._run("add").returncode, 0)
        r = self._run("bench")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((self.state / "current").read_text().strip(), "huihui-qwen3-4b")
        calls = (self.state / "calls").read_text()
        self.assertIn("use qwen35-4b\n", calls)
        self.assertIn("use qwen35-4b-uncensored\n", calls)
        self.assertTrue(calls.rstrip().endswith("use huihui-qwen3-4b"))
        rep = max((self.nvme / "backups" / "orin-models" / "reports").iterdir())
        res = json.loads((rep / "qwen35-4b.json").read_text())
        self.assertTrue(res["ok"])
        self.assertEqual(res["answer"]["tok_s"], 14.5)
        self.assertIn("qwen35-4b-uncensored", r.stdout)

    def test_bench_refuses_a_model_that_is_not_there(self):
        r = self._run("bench", "qwen35-4b")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("missing", r.stderr)
        self.assertFalse((self.state / "calls").exists())

    def test_tune_keeps_no_mmap_when_it_frees_memory(self):
        r = self._run("tune", FAKE_TUNE_GAIN="1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("kept --no-mmap", r.stdout)
        self.assertIn("SC_LLM_EXTRA=--flash-attn on --cache-type-k q8_0 --cache-type-v q8_0 --no-mmap\n",
                      self.env_file.read_text())
        self.assertEqual(len(self._backups()), 1)
        u = self._run("undo")
        self.assertEqual(u.returncode, 0, u.stderr)
        self.assertEqual(self.env_file.read_text(), self.env_text)

    def test_tune_reverts_when_nothing_is_gained(self):
        r = self._run("tune", FAKE_TUNE_GAIN="0", SC_TUNE_MIN_MB="100000")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("putting the old flags back", r.stderr)
        self.assertEqual(self.env_file.read_text(), self.env_text)
        self.assertEqual(self._backups(), [])

    def test_audit_off_a_jetson_says_so(self):
        env = {"SC_NVIDIA_SKILLS": str(REPO / "tools" / "nvidia-skills" / "skills")}
        r = self._run("audit", **env)
        if Path("/etc/nv_tegra_release").exists():
            self.skipTest("on a Jetson")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("run it on the Orin", r.stderr)


if __name__ == "__main__":
    unittest.main()
