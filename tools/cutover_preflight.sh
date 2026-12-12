#!/usr/bin/env bash
# Read-only preflight for the hard cutover on nano-desktop: ATHENA/ORACLE stack out,
# Sentient Core v3 in. It changes nothing: no service, file, container, package or
# Redis key is touched. It prints no command lines, environment files or token values.
#
#   cd ~/sc-v3 && sudo bash tools/cutover_preflight.sh 2>&1 | tee ~/cutover-preflight.txt
#
# Run with sudo so Docker, Redis and the owners of listening ports are visible.
set -u
export LC_ALL=C

EXPECT_HOST=nano-desktop
EXPECT_ED25519=SHA256:rEYwxWX82BjQHaG1XtLrPa4DzojLq6tQgj1KSVFvVsA   # fleet FLEET_STATE_2026-12-11
UNIT_GLOBS=('orin-*' 'gods-eye*' 'tempest*' 't3mp3st*' 'iptv-*' 'sentient-*' 'sc-*' 'sc.target'
            'airi*' 'ollama*' 'voice-companion*' 'mosquitto*' 'redis*')

REPO=$(cd "$(dirname "$0")/.." && pwd)
INSTALL="$REPO/deploy/v3/install.sh"
h() { printf '\n== %s\n' "$*"; }
have() { command -v "$1" >/dev/null 2>&1; }

h "identity"
host=$(hostname)
fp=$(ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub 2>/dev/null | awk '{print $2}')
echo "host=$host ed25519=$fp utc=$(date -u +%FT%TZ) euid=$EUID checkout=$(git -C "$REPO" rev-parse --short HEAD 2>/dev/null)"
if [[ "$host" != "$EXPECT_HOST" || "$fp" != "$EXPECT_ED25519" ]]; then
  echo "STOP: this is not the recorded nano-desktop. Nothing else was checked."
  exit 3
fi
(( EUID == 0 )) || echo "note: not root, so Docker, Redis and port owners may be hidden. Re-run with sudo."

h "units: name, enabled state"
systemctl list-unit-files --no-pager --no-legend "${UNIT_GLOBS[@]}" 2>/dev/null | awk '{printf "%-42s %s\n", $1, $2}'

h "units: state, memory, links (no command lines)"
for u in $(systemctl list-unit-files --no-pager --no-legend "${UNIT_GLOBS[@]}" 2>/dev/null | awk '{print $1}'); do
  [[ "$u" == *@.service ]] && continue
  printf '%s | ' "$u"
  systemctl show "$u" -p ActiveState -p ActiveEnterTimestamp -p MainPID -p MemoryCurrent -p CPUUsageNSec \
    -p User -p WorkingDirectory -p FragmentPath -p DropInPaths -p WantedBy -p RequiredBy -p Requires -p Wants \
    -p PartOf -p BindsTo 2>/dev/null | grep -v -e '=$' -e '=\[not set\]' | paste -sd' ' -
done

h "other ways the old stack can start"
echo "default target: $(systemctl get-default 2>/dev/null)"
systemctl list-timers --all --no-pager --no-legend 2>/dev/null | grep -Ei 'orin|athena|oracle|kiosk|sentient|airi' || echo "timers: none matching"
find /home/*/.config/autostart /etc/xdg/autostart -maxdepth 1 -type f -printf '%p\n' 2>/dev/null \
  | grep -Ei 'orin|athena|kiosk|oracle|chrom|firefox|airi' || echo "autostart: none matching"
find /home/*/.config/systemd/user -maxdepth 1 -printf '%p\n' 2>/dev/null \
  | grep -Ei 'orin|athena|kiosk|oracle|airi' || echo "user units: none matching"
for u in $(ls /home 2>/dev/null) root; do
  n=$(crontab -l -u "$u" 2>/dev/null | grep -civE '^\s*#' ; true)
  m=$(crontab -l -u "$u" 2>/dev/null | grep -ciE 'orin|athena|oracle|kiosk|sentient' ; true)
  [[ "${n:-0}" != 0 ]] && echo "crontab $u: $n entries, $m mention orin/athena/oracle/kiosk/sentient"
done

h "listening TCP: port, address, process"
ss -Htlnp 2>/dev/null | awk '{
  addr=$4; n=split(addr, a, ":"); port=a[n]; sub(":" port "$", "", addr);
  p="?"; if (match($0, /users:\(\("[^"]+"/)) { p=substr($0, RSTART+9, RLENGTH-10) }
  printf "%-6s %-24s %s\n", port, addr, p }' | sort -n -u
for p in 8770 18080 18081 8771; do
  if ss -Htln "sport = :$p" 2>/dev/null | grep -q .; then echo "v3 port $p: IN USE"; else echo "v3 port $p: free"; fi
done

h "memory and swap"
free -m | sed -n '1,3p'
swapon --show 2>/dev/null
for u in display-manager.service user.slice system.slice; do
  printf '%-24s %s\n' "$u" "$(systemctl show "$u" -p MemoryCurrent --value 2>/dev/null)"
done

h "apps to keep (Gods Eye, T3MP3ST): CPU, memory, ports, and what they connect to"
# All processes in each unit's cgroup, their lifetime CPU and resident memory, then the
# local TCP ports they listen on and the ports they talk to. A connection to a port the
# cutover removes (ATHENA's model or ORACLE) means the app breaks unless it is repointed.
for u in $(systemctl list-unit-files --no-pager --no-legend 'gods-eye*' 'godseye*' 'tempest*' 't3mp3st*' 2>/dev/null | awk '{print $1}'); do
  cg=$(systemctl show "$u" -p ControlGroup --value 2>/dev/null)
  echo "-- $u (cgroup ${cg:-none})"
  pids=$(cat "/sys/fs/cgroup${cg}/cgroup.procs" 2>/dev/null | paste -sd, -)
  [[ -n "$pids" ]] || { echo "   not running"; continue; }
  ps -o pid=,pcpu=,rss=,comm= -p "$pids" 2>/dev/null | awk '{printf "   pid %-7s cpu %5s%%  rss %6d MB  %s\n", $1, $2, $3/1024, $4}'
  re="pid=($(tr ',' '|' <<<"$pids")),"
  ss -Htlnp 2>/dev/null | grep -E "$re" | awk '{print "   listens " $4}' | sort -u
  # Outbound only: skip connections whose local port is one this app listens on.
  lports=$(ss -Htlnp 2>/dev/null | grep -E "$re" | awk '{n=split($4, a, ":"); print a[n]}' | sort -u | paste -sd'|' -)
  ss -Htnp state established 2>/dev/null | grep -E "$re" \
    | awk -v lp="^(${lports:-none})$" '{n=split($3, a, ":"); if (a[n] ~ lp) next; print "   talks to " $4}' \
    | sort | uniq -c | sort -rn | head -12
done

h "disks"
df -h / /mnt/orin-ai 2>/dev/null
findmnt -n -o TARGET,SOURCE,FSTYPE /opt/sc 2>/dev/null || echo "/opt/sc: not a mount point"
grep -E '[[:space:]]/opt/sc[[:space:]]' /etc/fstab 2>/dev/null || echo "fstab: no /opt/sc entry"
journalctl --disk-usage 2>/dev/null

h "docker"
image=$(grep -m1 '^IMAGE_DEFAULT=' "$INSTALL" | cut -d'"' -f2)
if have docker && docker info >/dev/null 2>&1; then
  root=$(docker info -f '{{.DockerRootDir}}' 2>/dev/null)
  echo "root=$root default_runtime=$(docker info -f '{{.DefaultRuntime}}' 2>/dev/null) runtimes=$(docker info -f '{{range $k, $v := .Runtimes}}{{$k}} {{end}}' 2>/dev/null)"
  [[ -n "$root" ]] && df -h "$root" | tail -1
  docker ps -a --format '{{.Names}} | {{.Image}} | {{.Status}}'
  echo "-- running containers: cpu, memory"
  docker stats --no-stream --format '{{.Name}} {{.CPUPerc}} {{.MemUsage}}' 2>/dev/null
  echo "-- images"
  docker images --format '{{.Repository}}:{{.Tag}} {{.Size}}' | head -40
  if docker image inspect "$image" >/dev/null 2>&1; then echo "v3 image present: $image"; else echo "v3 image NOT pulled: $image"; fi
else
  echo "docker: not usable here (missing, or run without sudo)"
fi

h "toolchain the installer needs"
for t in python3.10 python3 git cmake g++ curl age arecord aplay redis-cli; do
  printf '%-11s %s\n' "$t" "$(command -v "$t" || echo MISSING)"
done
python3 -c 'import venv' 2>/dev/null && echo "python3-venv: ok" || echo "python3-venv: MISSING"
if [[ -x /usr/local/cuda/bin/nvcc ]]; then
  /usr/local/cuda/bin/nvcc --version | tail -1
else
  echo "nvcc: MISSING at /usr/local/cuda/bin/nvcc (the whisper.cpp CUDA build needs it)"
fi
dpkg-query -W -f='${Package} ${Version}\n' nvidia-l4t-core nvidia-container-toolkit 'cuda-toolkit-12-*' 'cuda-nvcc-12-*' 2>/dev/null

h "models already on disk (v3 can copy instead of downloading)"
model=$(grep -m1 '^MODEL_FILE_DEFAULT=' "$INSTALL" | cut -d'"' -f2)
echo "v3 wants: $model"
find -L /mnt/orin-ai /opt/sc /root/.cache/huggingface -maxdepth 7 \
  \( -name '*.gguf' -o -name 'ggml-base.en.bin' -o -name 'en_GB-alba-medium.onnx' \) -size +1M \
  -printf '%k KB  %p\n' 2>/dev/null | sort -k3 | head -40

h "assistant memory stores (what the cutover must carry or archive)"
if have redis-cli; then
  echo "redis dbsize: $(redis-cli --no-auth-warning dbsize 2>&1 | head -1)"
  echo "-- key prefixes (count, prefix)"
  redis-cli --no-auth-warning --scan --count 1000 2>/dev/null | head -20000 | sed -E 's/[:{|].*//' | sort | uniq -c | sort -rn | head -15
  redis-cli --no-auth-warning info persistence 2>/dev/null | grep -E '^(rdb_last_save_time|aof_enabled):'
fi
echo "-- SQLite files under /mnt/orin-ai (outside _retired)"
find /mnt/orin-ai -maxdepth 5 -path /mnt/orin-ai/_retired -prune -o \
  \( -name '*.db' -o -name '*.sqlite' -o -name '*.sqlite3' \) -size +0 -printf '%k KB  %TY-%Tm-%Td  %p\n' 2>/dev/null | sort -k4 | head -30

h "backups"
ls -la --time-style=+%F_%H:%M /mnt/orin-ai/backups 2>/dev/null | tail -n +2

h "audio"
arecord -l 2>/dev/null | grep -E '^card' || echo "capture: none"
aplay -l 2>/dev/null | grep -E '^card' || echo "playback: none"
have lsusb && lsusb | grep -viE 'root hub|hub$'

h "internet (installer downloads)"
for u in https://huggingface.co https://ghcr.io/v2/ https://pypi.org/simple/pip/ https://github.com; do
  printf '%-30s %s\n' "$u" "$(curl -s -o /dev/null -m 8 -w '%{http_code}' "$u" 2>/dev/null || echo fail)"
done

h "done: nothing was changed"
