#!/usr/bin/env bash
# fetch-vision-model.sh — download the Phase 9 vision model pair onto the NVMe.
# Jack runs this himself, off-peak: ~1.6 GB over the house connection.
# Nothing here runs automatically and nothing deploys.
#
#   sudo deploy/v3/fetch-vision-model.sh [--check-only]
#
# Qwen3-VL-2B-Instruct Q4_K_M + Q8_0 mmproj from Qwen's official GGUF repo
# (Apache-2.0), pinned revision. Sizes and sha256 verified 2026-12-18.
# Files land in /opt/sc/models (what sc-llm's container sees); on this Orin
# that must resolve to the NVMe — the script refuses if free space < 4 GB,
# because root was 79% full when last checked.
#
# Qwen3-VL needs llama.cpp b6887+ (b6915+ recommended). The script checks the
# pinned container's llama-server version first and stops with a clear
# message if it is too old. Fallback if the container can't be bumped:
# SmolVLM2-2.2B-Instruct GGUF pair from ggml-org (similar size, weaker OCR);
# swap the two filenames + models.conf line and re-run with SC_VISION_REPO set.
set -euo pipefail
export LC_ALL=C

DIR=${SC_MODELS_DIR:-/opt/sc/models}
REPO=${SC_VISION_REPO:-Qwen/Qwen3-VL-2B-Instruct-GGUF}
REV=${SC_VISION_REV:-52d6c8ffea26cc873ac5ad116f8631268d7eb503}
MODEL=Qwen3VL-2B-Instruct-Q4_K_M.gguf
MODEL_BYTES=1107409952
MODEL_SHA=089d75c52f4b7ffc56ba998ffc50aae89fcafc755f9e7208aacca281dca6c2ae
MMPROJ=mmproj-Qwen3VL-2B-Instruct-Q8_0.gguf
MMPROJ_BYTES=445053216
MMPROJ_SHA=f9a68fabba69c3b81e153367b2c7521030b0fa8bb0de400c9599c8e6725f9c82
MIN_LLAMA_BUILD=6887

die() { echo "fetch-vision-model: $*" >&2; exit 1; }

check_llama() {
  # The pinned Jetson container's llama-server build, e.g. "version: 6915 (...)".
  local image ver build
  image=$(sed -n 's/^SC_LLM_IMAGE=//p' /etc/sc/llm.env 2>/dev/null | tail -1)
  [[ -n "$image" ]] || die "can't read SC_LLM_IMAGE from /etc/sc/llm.env (run with sudo on the Orin)"
  ver=$(docker run --rm --runtime nvidia "$image" llama-server --version 2>&1 | head -1) \
    || die "couldn't run llama-server from $image to check its version"
  build=$(grep -oE '[0-9]{4,}' <<<"$ver" | head -1)
  [[ -n "$build" ]] || die "couldn't parse llama-server version from: $ver"
  if (( build < MIN_LLAMA_BUILD )); then
    die "llama.cpp build $build is too old for Qwen3-VL (needs b$MIN_LLAMA_BUILD+).
Bump SC_LLM_IMAGE in /etc/sc/llm.env to a newer Jetson llama.cpp container first,
or use the SmolVLM2 fallback (see header). Nothing was downloaded."
  fi
  echo "fetch-vision-model: llama.cpp build $build OK (>= b$MIN_LLAMA_BUILD)"
}

check_space() {
  local free_kb
  free_kb=$(df -Pk "$DIR" | awk 'NR==2 {print $4}')
  (( free_kb > 4 * 1024 * 1024 )) \
    || die "only $((free_kb / 1048576)) GB free on $DIR; need 4 GB headroom. Is /opt/sc/models on the NVMe?"
}

fetch() {  # file bytes sha
  local file=$1 bytes=$2 sha=$3 url
  if [[ -f "$DIR/$file" ]] && [[ "$(stat -c %s "$DIR/$file")" == "$bytes" ]] \
     && echo "$sha  $DIR/$file" | sha256sum -c - >/dev/null 2>&1; then
    echo "fetch-vision-model: $file already here and verified"
    return 0
  fi
  url="https://huggingface.co/$REPO/resolve/$REV/$file"
  echo "fetch-vision-model: downloading $file ($((bytes / 1048576)) MB) from $REPO@$REV"
  curl -fL --retry 3 -C - -o "$DIR/$file.part" "$url"
  [[ "$(stat -c %s "$DIR/$file.part")" == "$bytes" ]] \
    || die "$file size mismatch after download; kept as $file.part, not installed"
  echo "$sha  $DIR/$file.part" | sha256sum -c - >/dev/null \
    || die "$file sha256 mismatch; kept as $file.part, not installed"
  [[ "$(head -c 4 "$DIR/$file.part")" == GGUF ]] || die "$file is not a GGUF file"
  mv -f "$DIR/$file.part" "$DIR/$file"
  echo "fetch-vision-model: $file verified (size + sha256 + GGUF magic)"
}

check_llama
mkdir -p "$DIR"
check_space
if [[ "${1:-}" == "--check-only" ]]; then
  echo "fetch-vision-model: checks passed; would download ~1.6 GB to $DIR. Re-run without --check-only off-peak."
  exit 0
fi
fetch "$MODEL" "$MODEL_BYTES" "$MODEL_SHA"
fetch "$MMPROJ" "$MMPROJ_BYTES" "$MMPROJ_SHA"
echo "fetch-vision-model: done. Next: add the qwen3-vl-2b line from models.conf.example"
echo "to /etc/sc/models.conf, list cameras in vision_cameras (sc.toml), install the"
echo "snapshot script in Home Assistant, then ask her to look at a camera (runbook section 30)."
