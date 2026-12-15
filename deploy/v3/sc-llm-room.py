#!/usr/bin/env python3
"""sc-llm-room: make physically free RAM for the model before sc-llm starts (ExecStartPre, root).

On Tegra the GPU allocates through NvMap, which needs pages that are free right now: it does not
make the kernel reclaim page cache or swap out idle processes. With 8 GB shared by CPU and GPU, a
big model (Qwen3 8B: a 4.4 GB weight buffer plus KV cache) fails with "NvMap error 12 / cudaMalloc
out of memory" although "available" memory looks enough. So, before each start:
  1. drop the page cache (and compact memory);
  2. if MemFree is still short of the model's file size + SC_LLM_HEADROOM_MB (default 900), briefly
     allocate and touch memory ("balloon") so the kernel moves idle pages (media apps, caches) to swap,
     then let it go. Those pages come back from swap when their programs next need them. The Orin runs
     with vm.swappiness=10 (it would rather drop cache than swap), so it is 100 while ballooning and
     put back afterwards.
Never fails the start: whatever it manages, sc-llm then tries, and sc-model rolls back on failure.

Usage (as the unit runs it): sc-llm-room [/etc/sc/llm.env]
"""

from __future__ import annotations

import mmap
import os
import subprocess
import sys
import time

MB = 1048576
STEP = 128 * MB
FLOOR = 350 * MB      # never let MemFree drop below this while ballooning
MAX_BALLOON = 6 * 1024 * MB
TIME_LIMIT_S = 150    # sc-model waits 300 s for the model to answer: leave it time to load


def env(path: str) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        with open(path, encoding="utf-8") as f:
            for raw in f:
                line = raw.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    out[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def meminfo(key: str) -> int:
    with open("/proc/meminfo", encoding="ascii") as f:
        for line in f:
            if line.startswith(key + ":"):
                return int(line.split()[1]) * 1024
    return 0


def main() -> None:
    cfg = env(sys.argv[1] if len(sys.argv) > 1 else "/etc/sc/llm.env")
    models = os.environ.get("SC_MODELS_DIR", "/opt/sc/models")
    try:
        size = os.path.getsize(os.path.join(models, cfg.get("SC_LLM_MODEL_FILE", "")))
    except OSError:
        size = 0
    need = size + int(cfg.get("SC_LLM_HEADROOM_MB", "900")) * MB
    subprocess.run(["sync"], check=False)
    for path, value in (("/proc/sys/vm/drop_caches", "3"), ("/proc/sys/vm/compact_memory", "1")):
        try:
            with open(path, "w", encoding="ascii") as f:
                f.write(value)
        except OSError:
            pass
    before = meminfo("MemFree")
    print(f"sc-llm-room: model {size // MB} MB, want {need // MB} MB free, have {before // MB} MB", flush=True)
    if before >= need:
        return
    chunks: list[mmap.mmap] = []
    t0 = time.monotonic()
    swappiness = "/proc/sys/vm/swappiness"
    try:
        with open(swappiness, encoding="ascii") as f:
            old = f.read().strip()
        with open(swappiness, "w", encoding="ascii") as f:
            f.write("100")
    except OSError:
        old = ""
    try:
        balloon(chunks, need, t0)
    finally:
        for m in chunks:
            m.close()
        if old:
            with open(swappiness, "w", encoding="ascii") as f:
                f.write(old)
    print(f"sc-llm-room: {meminfo('MemFree') // MB} MB free after {time.monotonic() - t0:.0f} s "
          f"(swap used {(meminfo('SwapTotal') - meminfo('SwapFree')) // MB} MB)", flush=True)


def balloon(chunks: list[mmap.mmap], need: int, t0: float) -> None:
    # What the balloon holds comes back as free memory when it is let go: stop once held + free is enough.
    while (meminfo("MemFree") + len(chunks) * STEP < need and len(chunks) * STEP < MAX_BALLOON
           and time.monotonic() - t0 < TIME_LIMIT_S):
        m = mmap.mmap(-1, STEP)
        m.write(b"\1" * STEP)  # touch every page: real memory, so the kernel has to make room
        chunks.append(m)
        if meminfo("MemFree") < FLOOR:
            chunks.pop().close()  # don't starve anyone: let the kernel catch up with swapping
            time.sleep(0.3)


if __name__ == "__main__":
    main()
