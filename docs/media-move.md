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

## Order

| # | Where | Step | Who |
|---|-------|------|-----|
| 1 | ATHENA PC | Set it never to sleep (Settings › System › Power › Screen and sleep › Never) | Jack |
| 2 | Orin | Plug in Ethernet. Wi-Fi would take days for the archive (see the size in step 3) | Jack |
| 3 | Orin | `bash deploy/v3/media-move.sh inventory` (read-only): how each app runs, the archive folder and its size | Jack runs, Claude reads |
| 4 | ATHENA PC | `deploy\athena-pc\media-setup.ps1 -ArchivePath <folder from 3> -WhatIf`, then without `-WhatIf` (as Administrator) | Jack |
| 5 | ATHENA PC | The four apps' web pages (below) | Jack, or Claude in his Chrome |
| 6 | Home Assistant | Its Jellyfin integration still points at the Orin's own Jellyfin (`192.168.1.160:8096`). Settings › Devices & services › Jellyfin › Reconfigure to `http://192.168.1.168:8096` with the Jellyfin login, then point "KEEP: play a movie" and the Watch tab at Jellyfin | Jack signs in; Claude does the KEEP side |
| 7 | Orin | `sudo bash deploy/v3/media-move.sh retire --dry-run`, then `retire` | Jack |
| 8 | Orin | Once a film plays from ATHENA's Jellyfin on the TV: `retire --archive` (the :8097 archive and the Orin's own Jellyfin on :8096) | Jack |
| 9 | Home Assistant | Stop and uninstall the Radarr, Prowlarr, qBittorrent and Jellyfin add-ons on the Pi | Jack, or Claude on his yes |
| 10 | Orin | After a week with nothing missing, delete the old config folders and the archive copy | Jack |

`retire` and `rollback` stop and start apps. They never delete files. Each run keeps a backup in
`/mnt/orin-ai/backups/media-move/<time>`, and `sudo bash deploy/v3/media-move.sh rollback` starts
everything again exactly as it was. Apps that `retire` stops are written to `/etc/sc/apps.hide`, so
ATHENA and KEEP stop listing them instead of showing them red.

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
