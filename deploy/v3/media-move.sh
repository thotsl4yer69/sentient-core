#!/usr/bin/env bash
# media-move.sh: the Orin's side of moving the media stack to the ATHENA PC (Jellyfin's machine).
#
#   sudo bash deploy/v3/media-move.sh inventory          read-only (sudo lets it see who owns each port): what serves each media port, where
#                                                        its config lives, the archive folder and its size
#   sudo bash deploy/v3/media-move.sh retire --dry-run   say what it would stop, change nothing
#   sudo bash deploy/v3/media-move.sh retire             stop and disable Sonarr, Radarr, Prowlarr and
#                                                        Transmission here, hide them from the Orin's status
#   sudo bash deploy/v3/media-move.sh retire --archive   also a films-only archive server on :8097 (only once KEEP's
#                                                        "play a movie" uses Jellyfin)
#   sudo bash deploy/v3/media-move.sh rollback [DIR]     start them again exactly as they were
#
# Run `retire` only after the ATHENA PC has the films and its own Sonarr/Radarr/Prowlarr are working
# (docs/media-move.md). Nothing is deleted: config folders and films stay on the NVMe until you
# delete them yourself. Each app is found by the port it listens on, whether it runs as a systemd
# unit or a Docker container, and how it was started is kept in the backup for `rollback`.
set -euo pipefail
export LC_ALL=C

ETC=${SC_ETC:-/etc/sc}
NVME=${SC_NVME:-/mnt/orin-ai}
BACKUPS=${SC_MEDIA_BACKUPS:-$NVME/backups/media-move}
PROC=${SC_PROC:-/proc}
HIDE=$ETC/apps.hide

# id:port:name, with _ for a space in the name. The archive (movies) is only touched with --archive, and only
# when a films-only unit serves it. Jellyfin and the films stay on the Orin (Jack, 21 Dec 2026).
APPS="sonarr:8989:Sonarr radarr:7878:Radarr prowlarr:9696:Prowlarr transmission:9091:Transmission"
ARCHIVE="movies:8097:Movie_archive"

DRY=0; CMD=""; ARG=""; WITH_ARCHIVE=0
for a in "$@"; do
  case "$a" in
    inventory|retire|rollback) CMD=$a ;;
    --dry-run) DRY=1 ;;
    --archive) WITH_ARCHIVE=1 ;;
    -h|--help) sed -n '2,19p' "$0"; exit 0 ;;
    /*) ARG=$a ;;
    *) echo "unknown argument: $a (try --help)" >&2; exit 2 ;;
  esac
done
[[ -n $CMD ]] || { sed -n '2,19p' "$0"; exit 2; }

say()  { printf '\033[1m[media-move]\033[0m %s\n' "$*"; }
warn() { printf '\033[33m[media-move]\033[0m %s\n' "$*"; }
die()  { printf '\033[31m[media-move] ERROR:\033[0m %s\n' "$*" >&2; exit 1; }
run()  { if (( DRY )); then printf '  would run: %s\n' "$*"; else "$@"; fi; }

pid_on() {  # the PID listening on TCP port $1, or nothing (ss shows other users' PIDs only to root)
  ss -ltnpH "sport = :$1" 2>/dev/null | grep -o 'pid=[0-9]*' | head -n 1 | cut -d= -f2 || true
}

listening() {  # something listens on TCP port $1, whoever owns it
  [[ -n $(ss -ltnH "sport = :$1" 2>/dev/null) ]]
}

container_on() {  # the full ID of the Docker container that publishes port $1, or nothing.
  # A published port is held by docker-proxy, whose cgroup is docker.service: never the container's own.
  command -v docker >/dev/null 2>&1 || return 0
  local id
  id=$(docker ps --format '{{.ID}} {{.Ports}}' 2>/dev/null | grep -E "[:]$1->|^[0-9a-f]+ $1/tcp" | head -n 1 | cut -d' ' -f1 || true)
  [[ -n $id ]] && docker inspect --format '{{.Id}}' "$id" 2>/dev/null || true
}

find_app() {  # find_app PORT -> "docker ID" | "unit NAME" | "process PID" | "listening" | nothing
  local port=$1 cid pid
  cid=$(container_on "$port")
  if [[ -n $cid ]]; then echo "docker $cid"; return; fi
  pid=$(pid_on "$port")
  if [[ -n $pid ]]; then owner "$pid"; return; fi
  if listening "$port"; then echo "listening"; fi
}

owner() {  # owner PID -> "unit NAME" | "docker ID" | "process PID"
  local pid=$1 cg id unit
  cg=$(cat "$PROC/$pid/cgroup" 2>/dev/null || true)
  id=$(grep -oE 'docker[-/]([0-9a-f]{64})' <<<"$cg" | head -n 1 | grep -oE '[0-9a-f]{64}' || true)
  if [[ -n $id ]]; then echo "docker $id"; return; fi
  unit=$(grep -oE '[^/]+\.service' <<<"$cg" | tail -n 1 || true)
  case $unit in docker.service|containerd.service) unit="" ;; esac  # never the app: stopping it stops every container
  if [[ -n $unit ]]; then echo "unit $unit"; return; fi
  echo "process $pid"
}

describe() {  # describe KIND REF: one line about how it is started and where it keeps data
  case $1 in
    unit)
      local en exe
      en=$(systemctl is-enabled "$2" 2>/dev/null || true)
      exe=$(systemctl show -p ExecStart --value "$2" 2>/dev/null | grep -oE 'path=[^ ;]+' | head -n 1 | cut -d= -f2 || true)
      echo "systemd unit $2 ($en), runs ${exe:-?}" ;;
    docker)
      docker inspect --format '{{.Name}} image {{.Config.Image}}, restart {{.HostConfig.RestartPolicy.Name}}, mounts:{{range .Mounts}} {{.Source}}->{{.Destination}}{{end}}' "$2" 2>/dev/null \
        | sed 's#^/##; s#^#docker container #' || echo "docker container $2" ;;
    process)
      echo "process $2 ($(tr '\0' ' ' < "$PROC/$2/cmdline" 2>/dev/null | cut -c1-120))" ;;
  esac
}

inventory() {
  local spec id port name pid o
  say "media apps on this Orin:"
  for spec in $APPS $ARCHIVE; do
    IFS=: read -r id port name <<<"$spec"
    name=${name//_/ }
    read -r -a o <<<"$(find_app "$port")"
    if [[ -z ${o[0]:-} ]]; then printf '  %-15s :%-5s nothing listening\n' "$name" "$port"; continue; fi
    if [[ ${o[0]} == listening ]]; then printf '  %-15s :%-5s listening (run with sudo to see which program)\n' "$name" "$port"; continue; fi
    printf '  %-15s :%-5s %s\n' "$name" "$port" "$(describe "${o[0]}" "${o[1]}")"
    if [[ $id == movies && ${o[0]} != docker ]]; then
      local cwd
      cwd=$(readlink "$PROC/$(pid_on "$port")/cwd" 2>/dev/null || true)
      [[ -n $cwd ]] && printf '  %-21s serves from %s\n' "" "$cwd"
    fi
  done
  say "folders on the NVMe that look like media (size, films):"
  local d
  while IFS= read -r d; do
    printf '  %-48s %8s  %s films\n' "$d" "$(du -sh "$d" 2>/dev/null | cut -f1)" \
      "$(find "$d" -type f \( -iname '*.mkv' -o -iname '*.mp4' -o -iname '*.avi' -o -iname '*.m4v' \) 2>/dev/null | wc -l)"
  done < <(find "$NVME" -maxdepth 3 -type d \( -iname movies -o -iname films -o -iname media -o -iname downloads -o -iname tv \) 2>/dev/null | sort)
  say "network: $(ip -br link 2>/dev/null | awk '$2=="UP"{printf "%s ", $1}')(copy over Ethernet: Wi-Fi here sends ~115 KB/s)"
}

retire() {
  [[ $EUID -eq 0 || -n ${SC_DEPLOY_TEST:-} ]] || die "run with sudo"
  local B; B=$BACKUPS/$(date +%Y%m%d-%H%M%S)
  local list=$APPS spec id port name pid o state hidden=""
  (( WITH_ARCHIVE )) && list="$list $ARCHIVE"
  run mkdir -p "$B"
  if [[ -f $HIDE ]]; then run cp -a "$HIDE" "$B/apps.hide"; else run touch "$B/no-apps.hide"; fi
  for spec in $list; do
    IFS=: read -r id port name <<<"$spec"
    name=${name//_/ }
    read -r -a o <<<"$(find_app "$port")"
    if [[ -z ${o[0]:-} ]]; then say "$name (:$port): not running, nothing to stop"; hidden="$hidden $id"; continue; fi
    if [[ $id == movies && ${o[0]} == unit && ! ${o[1]} =~ (movie|archive|film) ]]; then
      warn "$name (:$port) is served by ${o[1]}, which does more than films: left running. Stop the archive in it yourself."
      continue
    fi
    case ${o[0]} in
      unit)
        state=$(systemctl is-enabled "${o[1]}" 2>/dev/null || true)
        say "$name: stopping and disabling ${o[1]} (was $state)"
        (( DRY )) || echo "unit ${o[1]} $state" >> "$B/stopped"
        run systemctl disable --now "${o[1]}" ;;
      docker)
        state=$(docker inspect --format '{{.HostConfig.RestartPolicy.Name}}' "${o[1]}" 2>/dev/null || echo no)
        say "$name: stopping container ${o[1]:0:12} (restart policy was $state)"
        (( DRY )) || echo "docker ${o[1]} ${state:-no}" >> "$B/stopped"
        run docker update --restart=no "${o[1]}"
        run docker stop "${o[1]}" ;;
      listening)
        warn "$name (:$port) is listening but its owner can't be seen: left running" ;;
      *)
        warn "$name (:$port) is a bare process (${o[1]}), not a unit or container: stop it yourself; left running" ;;
    esac
    [[ ${o[0]} == process || ${o[0]} == listening ]] || hidden="$hidden $id"
  done
  for id in $hidden; do
    [[ $id == movies ]] && continue  # the archive is not one of sc-apps' entries
    if ! grep -qx "$id" "$HIDE" 2>/dev/null; then
      if (( DRY )); then echo "  would add $id to $HIDE"; else echo "$id" >> "$HIDE"; fi
    fi
  done
  if systemctl cat sc-apps.service >/dev/null 2>&1; then run systemctl restart sc-apps.service; fi
  if (( DRY )); then say "dry run: nothing changed"; return; fi
  say "done. Their files are untouched. Undo: sudo bash $0 rollback"
}

rollback() {
  [[ $EUID -eq 0 || -n ${SC_DEPLOY_TEST:-} ]] || die "run with sudo"
  local from=${ARG:-$(find "$BACKUPS" -mindepth 1 -maxdepth 1 -type d 2>/dev/null | sort | tail -n 1)}
  from=${from%/}
  [[ -n $from && -d $from ]] || die "no backup in $BACKUPS"
  say "starting again what $from stopped"
  local kind ref state
  if [[ -f $from/stopped ]]; then
    while read -r kind ref state; do
      case $kind in
        unit) [[ $state == enabled ]] && run systemctl enable "$ref"; run systemctl start "$ref" ;;
        docker) run docker update --restart="${state:-no}" "$ref"; run docker start "$ref" ;;
      esac
    done < "$from/stopped"
  fi
  if [[ -f $from/apps.hide ]]; then run cp -a "$from/apps.hide" "$HIDE"; elif [[ -f $from/no-apps.hide ]]; then run rm -f "$HIDE"; fi
  if systemctl cat sc-apps.service >/dev/null 2>&1; then run systemctl restart sc-apps.service; fi
  say "rolled back"
}

case $CMD in
  inventory) inventory ;;
  retire) retire ;;
  rollback) rollback ;;
esac
