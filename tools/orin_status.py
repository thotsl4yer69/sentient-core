#!/usr/bin/env python3
"""orin_status.py: one read-only report of what is actually live on the Orin.

    sudo python3 tools/orin_status.py            # from /mnt/orin-ai/sentient-core
    sudo python3 tools/orin_status.py --fetch    # also `git fetch origin` first (read-only for the Orin)

Several sessions and agents change this Orin, so "is X deployed?" kept being a guess. This answers it
in one paste, and changes nothing:

  1. Code: which commit the installed sc package (/opt/sc/venv) really is. Every installed file is
     hashed the way git hashes blobs and matched against recent commits of the checkout, so it names
     the commit even when nobody wrote it down, and lists the files that match none.
  2. Deploys: the newest run of each deploy script (from its backup folder), and the last RESULT line
     of its log when there is one.
  3. Services: every sc-* unit, active and enabled, with anything off that should be on called out.
  4. Model and memory: the loaded model, sc-llm's memory cap, free RAM, and RAM per service: each sc-* unit
     (systemd's own count), each Docker container, and the biggest other programs (desktop, media apps).
  5. Cortana's database: which task tables exist (Phases 2-9 add them), opened read-only.
  6. Network: Wi-Fi bitrate and whether Ethernet has a cable, and whether Home Assistant answers.

No tokens, passwords or memory contents are printed. Every path can be moved with an SC_* variable
(used by the tests).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(os.environ.get("SC_REPO", Path(__file__).resolve().parents[1]))
PKG = os.environ.get("SC_PKG_DIR", "")
VENV_PY = Path(os.environ.get("SC_PREFIX", "/opt/sc")) / "venv" / "bin" / "python"
BACKUPS = Path(os.environ.get("SC_BACKUPS", "/mnt/orin-ai/backups"))
DB = Path(os.environ.get("SC_DB", "/var/lib/sc/sc.db"))
ETC = Path(os.environ.get("SC_ETC", "/etc/sc"))
UNITDIR = Path(os.environ.get("SC_UNIT_DIR", "/etc/systemd/system"))
HA_URL = os.environ.get("SC_HA_URL", "http://192.168.1.143/")
HEALTH_URL = os.environ.get("SC_HEALTH_URL", "http://127.0.0.1:8770/healthz")
WIFI = os.environ.get("SC_WIFI_IF", "wlP1p1s0")
COMMITS = int(os.environ.get("SC_STATUS_COMMITS", "80"))

# Units that are meant to be running when the Orin is healthy. sc-voice and sc-sdr wait for hardware.
CORE_UNITS = ("sc-llm", "sc-core", "sc-stt", "sc-apps", "sc-agent", "sc-avatar", "sc-wyoming",
              "sc-model-picker")
WAITS_FOR_HARDWARE = {"sc-voice": "a USB sound card", "sc-sdr": "the RTL-SDR dongle"}
# Folders the deploy scripts back up into, newest run = newest sub-folder.
DEPLOYS = ("cortana-everything", "athena-rework", "athena-update", "orin-models", "library-no-blackbox",
           "cortana-upgrade", "media-move")
# Tables the newer Cortana phases add; their absence means that part isn't installed, not broken.
TASK_TABLES = ("request_watches", "pending_actions", "heartbeat_state", "actions", "open_loops_store",
               "timers", "lessons")


def run(cmd: list[str], cwd: Path | None = None, timeout: int = 20, any_rc: bool = False) -> str:
    """stdout of cmd, or "" if it fails (unless any_rc) or isn't installed."""
    if not shutil.which(cmd[0]):
        return ""
    try:
        r = subprocess.run(cmd, check=False, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return r.stdout if (r.returncode == 0 or any_rc) else ""


def blob_sha(path: Path) -> str:
    data = path.read_bytes()
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def pkg_dir() -> Path | None:
    if PKG:
        return Path(PKG)
    py = str(VENV_PY) if VENV_PY.exists() else sys.executable
    probe = ("import importlib.util,pathlib;s=importlib.util.find_spec('sc');"
             "print(pathlib.Path(s.origin).parent if s and s.origin else '')")
    out = run([py, "-I", "-c", probe], cwd=Path("/"))
    p = out.strip()
    return Path(p) if p else None


def installed_files(pkg: Path) -> dict[str, str]:
    """sc/<rel> -> blob sha for every .py/.js/.mjs/.css/.html/.md the package ships."""
    out: dict[str, str] = {}
    for f in pkg.rglob("*"):
        if f.is_file() and "__pycache__" not in f.parts and f.suffix in {".py", ".mjs", ".js", ".css", ".html"}:
            out["sc/" + f.relative_to(pkg).as_posix()] = blob_sha(f)
    return out


def tree(rev: str) -> dict[str, str]:
    out = run(["git", "ls-tree", "-r", rev, "--", "sc"], cwd=REPO)
    t: dict[str, str] = {}
    for line in out.splitlines():
        meta, _, path = line.partition("\t")
        parts = meta.split()
        if len(parts) == 3 and parts[1] == "blob":
            t[path] = parts[2]
    return t


def code_section(fetch: bool) -> tuple[list[str], dict]:
    lines: list[str] = []
    facts: dict = {}
    if not (REPO / ".git").exists():
        return [f"checkout: {REPO} is not a git checkout"], facts
    if fetch:
        run(["git", "fetch", "-q", "origin"], cwd=REPO, timeout=120)
    branch = run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=REPO).strip() or "?"
    head = run(["git", "log", "-1", "--format=%h %cs %s", "HEAD"], cwd=REPO).strip()
    lines.append(f"checkout: {REPO} on {branch} at {head}")
    main = run(["git", "rev-parse", "--verify", "-q", "origin/main"], cwd=REPO).strip()
    if main:
        behind = run(["git", "rev-list", "--count", "HEAD..origin/main"], cwd=REPO).strip()
        if behind and behind != "0":
            lines.append(f"  {behind} commit(s) behind origin/main (as last fetched)")
    pkg = pkg_dir()
    if not pkg or not pkg.is_dir():
        lines.append("installed package: not found (is /opt/sc/venv there?)")
        return lines, facts
    if pkg.resolve().is_relative_to(REPO.resolve()):
        lines.append(f"installed package: {pkg} is the checkout itself (editable install), so it runs HEAD")
        return lines, facts
    have = installed_files(pkg)
    revs = run(["git", "rev-list", f"--max-count={COMMITS}", "--all"], cwd=REPO).split()
    best, best_n, best_t = "", -1, {}
    for rev in revs:
        t = tree(rev)
        n = sum(1 for p, s in have.items() if t.get(p) == s)
        if n > best_n:
            best, best_n, best_t = rev, n, t
        if n == len(have):
            break
    if not best:
        lines.append(f"installed package: {pkg}, {len(have)} files, no commits to compare")
        return lines, facts
    desc = run(["git", "log", "-1", "--format=%h %cs %s", best], cwd=REPO).strip()
    odd = sorted(p for p, s in have.items() if best_t.get(p) != s)
    exact = not odd
    facts.update(installed_commit=best[:7], exact=exact)
    lines.append(f"installed package: {pkg}")
    lines.append(f"  closest commit: {desc}  ({best_n} of {len(have)} files identical)")
    if odd:
        lines.append("  files that differ from it (hand edits or a partial deploy):")
        lines += [f"    {p}" for p in odd[:15]]
        if len(odd) > 15:
            lines.append(f"    ... and {len(odd) - 15} more")
    head_t = tree("HEAD")
    if head_t and any(head_t.get(p) != s for p, s in have.items()):
        lines.append("  the checkout's HEAD is NOT what is installed")
    return lines, facts


def newest(dir_: Path) -> Path | None:
    subs = [p for p in dir_.iterdir() if p.is_dir() and p.name[:1].isdigit()] if dir_.is_dir() else []
    return max(subs, key=lambda p: p.stat().st_mtime) if subs else None


def deploys_section() -> list[str]:
    lines: list[str] = []
    for name in DEPLOYS:
        d = newest(BACKUPS / name)
        if not d:
            continue
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(d.stat().st_mtime))
        result = ""
        for log in sorted(d.glob("*.log")):
            for line in log.read_text(errors="replace").splitlines():
                if "RESULT" in line or "rolled back" in line.lower():
                    result = re.sub(r"\x1b\[[0-9;]*m", "", line).strip()
        lines.append(f"{name}: last run {when} ({d.name}){'  ' + result if result else ''}")
    return lines or ["no deploy backup folders found under " + str(BACKUPS)]


def systemctl(*args: str) -> str:
    return run(["systemctl", *args], any_rc=True).strip()


def services_section() -> tuple[list[str], list[str]]:
    units = sorted({p.stem for p in UNITDIR.glob("sc-*.service")} | set(CORE_UNITS) | set(WAITS_FOR_HARDWARE))
    lines, problems = [], []
    for u in units:
        active = systemctl("is-active", f"{u}.service") or "unknown"
        enabled = systemctl("is-enabled", f"{u}.service") or "unknown"
        note = ""
        if u in CORE_UNITS and active != "active":
            note = "  <- should be running"
            problems.append(f"{u} is {active}")
        elif u in WAITS_FOR_HARDWARE and active != "active":
            note = f"  (waits for {WAITS_FOR_HARDWARE[u]})"
        lines.append(f"{u:18} {active:10} {enabled}{note}")
    return lines, problems


def model_section() -> list[str]:
    lines = []
    try:
        with urllib.request.urlopen(HEALTH_URL, timeout=5) as r:
            h = json.load(r)
        llm = h.get("llm") or {}
        lines.append(f"Cortana health: {h.get('status', '?')}, model {llm.get('model', '?')}, "
                     f"db {h.get('db', '?')}")
    except (OSError, ValueError, urllib.error.URLError):
        lines.append("Cortana health: no answer on " + HEALTH_URL)
    env = systemctl("show", "-p", "Environment", "--value", "sc-llm.service")
    cap = re.search(r"SC_LLM_MEMORY=(\S+)", env)
    lines.append("sc-llm memory cap: " + (cap.group(1) if cap else "not set in the unit"))
    mem = Path("/proc/meminfo")
    if mem.exists():
        info = dict(line.split(":", 1) for line in mem.read_text().splitlines() if ":" in line)
        avail = int(info.get("MemAvailable", "0 kB").split()[0]) // 1024
        total = int(info.get("MemTotal", "0 kB").split()[0]) // 1024
        lines.append(f"RAM: {avail} MB free of {total} MB")
    conf = ETC / "models.conf"
    if conf.exists():
        names = [ln.split()[0] for ln in conf.read_text().splitlines() if ln.strip() and not ln.startswith("#")]
        lines.append(f"models on offer: {', '.join(names[:8])}")
    return lines


def _mb(n: float) -> str:
    return f"{n / 1048576:,.0f} MB"


PROC = Path(os.environ.get("SC_PROC", "/proc"))


def ram_section(proc: Path = PROC, top: int = 12) -> list[str]:
    """RAM per service, largest first: systemd units, Docker containers, then other programs by name."""
    rows: list[tuple[int, str]] = []
    units = sorted({p.stem for p in UNITDIR.glob("sc-*.service")} | set(CORE_UNITS))
    for u in units:
        v = systemctl("show", "-p", "MemoryCurrent", "--value", f"{u}.service")
        if v.isdigit() and int(v) > 0:
            rows.append((int(v), f"{u} (unit)"))
    stats = run(["docker", "stats", "--no-stream", "--format", "{{.Name}}\t{{.MemUsage}}"], timeout=40)
    units_mult = {"b": 1, "kib": 1024, "mib": 1048576, "gib": 1073741824, "kb": 1000, "mb": 1000**2, "gb": 1000**3}
    for line in stats.splitlines():
        name, _, use = line.partition("\t")
        m = re.match(r"\s*([\d.]+)\s*([KMG]i?B|B)", use, re.IGNORECASE)
        if m:
            rows.append((int(float(m.group(1)) * units_mult[m.group(2).lower()]), f"{name} (container)"))
    # Everything else: resident memory per program name, skipping what the units and containers already hold.
    seen_cg = ("/system.slice/sc-", "/docker/", "docker-", "/system.slice/docker")
    by_name: dict[str, int] = {}
    for d in proc.glob("[0-9]*"):
        try:
            cg = (d / "cgroup").read_text()
            if any(x in cg for x in seen_cg):
                continue
            status = (d / "status").read_text()
        except OSError:
            continue
        name = re.search(r"^Name:\s*(.+)$", status, re.MULTILINE)
        rss = re.search(r"^VmRSS:\s*(\d+) kB", status, re.MULTILINE)
        if name and rss:
            by_name[name.group(1)] = by_name.get(name.group(1), 0) + int(rss.group(1)) * 1024
    rows += [(v, f"{k} (program)") for k, v in by_name.items()]
    rows.sort(reverse=True)
    if not rows:
        return ["no per-service numbers (run with sudo on the Orin)"]
    return [f"{_mb(n):>9}  {label}" for n, label in rows[:top]]


def db_section() -> list[str]:
    if not DB.exists():
        return [f"{DB}: not found"]
    try:
        con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=2)
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        con.close()
    except sqlite3.Error as e:
        return [f"{DB}: can't open read-only ({e.__class__.__name__})"]
    have = [t for t in TASK_TABLES if t in tables]
    missing = [t for t in TASK_TABLES if t not in tables]
    out = [f"{DB}: {len(tables)} tables; Cortana task tables {len(have)} of {len(TASK_TABLES)}"]
    if missing:
        out.append("  not created yet: " + ", ".join(missing) + " (those phases haven't run here)")
    return out


def network_section() -> list[str]:
    lines = []
    link = run(["iw", "dev", WIFI, "link"])
    m = re.search(r"tx bitrate:\s*([\d.]+ MBit/s)", link)
    sig = re.search(r"signal:\s*(-?\d+ dBm)", link)
    if link:
        lines.append(f"Wi-Fi {WIFI}: " + (f"{m.group(1)}" if m else "connected") + (f", {sig.group(1)}" if sig else ""))
    for nic in sorted(Path("/sys/class/net").glob("e*")) if Path("/sys/class/net").exists() else []:
        carrier = (nic / "carrier").read_text().strip() if (nic / "carrier").exists() else "?"
        lines.append(f"Ethernet {nic.name}: {'cable in' if carrier == '1' else 'no cable'}")
    try:
        with urllib.request.urlopen(HA_URL, timeout=5) as r:
            lines.append(f"Home Assistant {HA_URL}: answers ({r.status})")
    except urllib.error.HTTPError as e:
        lines.append(f"Home Assistant {HA_URL}: answers ({e.code})")
    except (OSError, urllib.error.URLError):
        lines.append(f"Home Assistant {HA_URL}: no answer")
    return lines


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--fetch", action="store_true", help="git fetch origin first")
    a = ap.parse_args(argv)
    print(f"== Orin status {time.strftime('%Y-%m-%d %H:%M %Z')} ==")
    code, facts = code_section(a.fetch)
    sections = [("Code", code), ("Deploys", deploys_section())]
    svc, problems = services_section()
    sections += [("Services", svc), ("Model and memory", model_section()), ("RAM per service, largest first", ram_section()),
                 ("Cortana's database", db_section()),
                 ("Network", network_section())]
    for title, lines in sections:
        print(f"\n-- {title}")
        for line in lines:
            print("  " + line)
    summary = []
    if facts.get("installed_commit"):
        summary.append(f"installed {facts['installed_commit']}{'' if facts.get('exact') else ' (with differences)'}")
    summary.append("all core services up" if not problems else "DOWN: " + "; ".join(problems))
    print("\nSUMMARY: " + ", ".join(summary))
    return 0


if __name__ == "__main__":
    sys.exit(main())
