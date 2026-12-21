# Moving the media stack to the ATHENA PC

Jack chose this on 17 Dec 2026 (Melbourne): Sonarr, Radarr, Prowlarr, the torrent client and the film
archive move off the Orin to the ATHENA PC, beside Jellyfin. That only works if **the ATHENA PC stays on
24/7**. If it sleeps or is off at night, downloads stop and the TV can't play films. Jack confirmed on
21 Dec 2026 that ATHENA runs 24/7.

Measured on the Orin on 21 Dec 2026 (`orin-ram.sh report`): 1032 MB free of 7619 MB. The Orin's own
Jellyfin container uses 660 MB, Prowlarr 180, Radarr 178 and Sonarr 166: about 1.2 GB that this move
gives back to Cortana. The Orin already runs without its desktop, so that frees nothing more.

Why move it:
- The Orin sends only ~115 KB/s on Wi-Fi.
- Torrents and four web apps compete with Cortana for its 7.4 GB of shared RAM.
- The archive is a second film library beside Jellyfin.

The Home Assistant Pi also runs a **second** copy of Radarr, Prowlarr and qBittorrent as add-ons, with
a stopped Jellyfin add-on. That Pi already loses power about 48 times a day, so those add-ons go too.

## Decision on 21 Dec 2026: films and Jellyfin stay on the Orin

Jack's call: "leave the films on the orin, i dont have space on the pc rn". The inventory that day found
371 GB (121 files) in `/mnt/orin-ai/media/movies`, the Orin on Wi-Fi only, and no torrent client running on
the Orin (Transmission not listening, the downloads folder empty). So Sonarr, Radarr and Prowlarr sit idle
there while holding about 520 MB. Jellyfin (660 MB), the films and Home Assistant's Jellyfin link stay as
they are.

| # | Where | Step | Who |
|---|-------|------|-----|
| 1 | Orin | `sudo bash deploy/v3/media-move.sh inventory` (read-only; sudo shows which container owns each port) | Jack runs, Claude reads |
| 2 | Orin | Prowlarr (`http://192.168.1.160:9696`): System › Backup › Backup Now, download it to ATHENA. Same in Sonarr and Radarr | Jack |
| 3 | Orin | `sudo bash deploy/v3/media-move.sh retire --dry-run`, then `retire`: stops Sonarr, Radarr, Prowlarr (and Transmission if it runs), keeps their config | Jack |
| 4 | Orin | `sudo bash deploy/v3/orin-status` or `free -m`: about 520 MB more free | Jack |
| 5 | ATHENA PC | Later, once it has disk space for downloads: `deploy\athena-pc\media-setup.ps1 -WhatIf`, then without `-WhatIf` (as Administrator), and restore the backups from step 2 | Jack |

`retire` never stops `docker.service`, Jellyfin, or a service that does more than films (the :8097 archive is
served by `operator-console.service`, so `--archive` leaves it running). `sudo bash deploy/v3/media-move.sh
rollback` starts everything again exactly as it was.

The rest of this page is the full move, for when ATHENA has room for the films.

## Full move (when ATHENA has room)

| # | Where | Step | Who |
|---|-------|------|-----|
| 1 | Orin | Plug in Ethernet. Wi-Fi sends ~115 KB/s: 371 GB would take weeks | Jack |
| 2 | ATHENA PC | `media-setup.ps1 -ArchivePath /mnt/orin-ai/media/movies -WhatIf`, then without `-WhatIf` | Jack |
| 3 | ATHENA PC | Install Jellyfin, add the copied folder as the Movies library | Jack |
| 4 | Home Assistant | Reconfigure the Jellyfin integration to ATHENA, point "KEEP: play a movie" at Jellyfin | Jack signs in; Claude does KEEP |
| 5 | Orin | Stop the Orin's Jellyfin container and the archive by hand once a film plays from ATHENA | Jack |

## Step 5: the apps on the ATHENA PC

- **Jellyfin** (`http://localhost:8096`): on 21 Dec nothing answered on ATHENA's port 8096, so the setup
  script now installs Jellyfin and opens 8096 to the home network. Finish its first-run wizard with your own
  login, then Dashboard › Libraries › Movies › add the folder that the copy made under `D:\Media\Movies`, then scan.
- **Prowlarr** (`http://localhost:9696`):
  - On the Orin's Prowlarr (`http://192.168.1.160:9696`), System › Backup › Backup Now, then download it.
  - Here, System › Backup › Restore that file. The indexers carry over, and Prowlarr keeps no film paths.
- **Radarr** (`http://localhost:7878`):
  - Settings › Media Management › Root Folders › `D:\Media\Movies`.
  - Movies › Library Import: it finds the copied films and matches them.
  - Settings › Download Clients › qBittorrent (`localhost:8080`).
  - Settings › Apps in Prowlarr › add Radarr, so the indexers sync.

  A fresh install with Library Import is used instead of restoring the Orin's Radarr backup, because
  that backup holds Linux paths.
- **Sonarr** (`http://localhost:8989`): same as Radarr, with the TV folder.
- **qBittorrent** (`http://localhost:8080`):
  - Options › Downloads: save to `D:\Media\Downloads`.
  - Options › Web UI: set a password.
  - Before step 7, let any download still running on the Orin's Transmission finish.

## What changes for Cortana

`script.keep_play_movie` plays `http://192.168.1.160:8097/movies/<file>` today. When a title isn't in the
archive, Cortana already falls back to Jellyfin (sc/brain.py). After step 6 Jellyfin is the only library,
so the fallback becomes the normal path. Step 8 waits for that.
