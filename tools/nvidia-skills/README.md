# NVIDIA Jetson skills (vendored)

Copied unchanged from [NVIDIA/skills](https://github.com/NVIDIA/skills) (`main`, fetched 2026-12-19),
Apache-2.0 (`LICENSE-APACHE`). The SKILL.md files are NVIDIA's own instructions for each tool.
Chosen with NVIDIA's skill finder for nano-desktop (Orin Nano Super 8 GB, JetPack 6 / L4T R36.4.7,
llama.cpp in the NVIDIA-AI-IOT container):

| Skill | Used for here | Changes the Orin? |
|---|---|---|
| `jetson-diagnostic` | identity, memory, GPU, thermal and power snapshot (`snapshot.sh`) | no |
| `jetson-memory-audit` | before/after memory numbers (`audit.sh`) | no |
| `jetson-inference-mem-tune` | llama.cpp flags for the audit (`recommend.py`): its `--no-mmap` advice is what `orin-models.sh tune` tries | no (the tool only prints) |
| `jetson-headless-mode` | what turning the desktop off would free (`plan.sh`) | `plan.sh` no; `apply.sh --apply` yes, and nothing here runs it |
| `jetson-llm-benchmark` | `llama-bench` in the llama.cpp container (`bench_llama_cpp.sh`), for a model that isn't loaded | no, but stop sc-llm first for RAM |

`deploy/v3/orin-models.sh audit` runs the first four read-only and saves their JSON.
Not taken: TensorRT Edge-LLM (`edge-llm-*`: JetPack 7 / Thor), vLLM/SGLang serving and speculative
decoding (`jetson-llm-serve`, `jetson-speculative-decoding`: too big for 8 GB beside Whisper), and the
pre-flash BSP skills (`jetson-optimize-memory`, `jetson-customize-*`: reflashing).
