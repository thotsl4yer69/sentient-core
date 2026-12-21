<#
.SYNOPSIS
  The ATHENA PC's side of moving the media stack off the Orin (docs/media-move.md).

.DESCRIPTION
  1. Installs Jellyfin, Sonarr, Radarr, Prowlarr and qBittorrent with winget (each is skipped if already
     there), and opens Jellyfin's port 8096 to the home network so the TV and Home Assistant reach it.
  2. Copies the Orin's film archive into Jellyfin's movie folder over SSH (sftp, resumable: run it
     again after a drop and it carries on), then checks file count and bytes against the Orin.
  3. Prints the few steps left to do in each app's web page.

  Nothing on the Orin is changed. Run it in PowerShell as Administrator:
    powershell -ExecutionPolicy Bypass -File deploy\athena-pc\media-setup.ps1 -ArchivePath /mnt/orin-ai/media/movies -WhatIf
    powershell -ExecutionPolicy Bypass -File deploy\athena-pc\media-setup.ps1 -ArchivePath /mnt/orin-ai/media/movies
  ArchivePath is the folder `bash deploy/v3/media-move.sh inventory` printed on the Orin.

.PARAMETER Library
  Where the films go on this PC (Jellyfin's movie library). Default D:\Media\Movies.
#>
[CmdletBinding(SupportsShouldProcess)]
param(
  [Parameter(Mandatory)] [string] $ArchivePath,
  [string] $OrinHost = '192.168.1.160',
  [string] $OrinUser = 'nano',
  [string] $Library = 'D:\Media\Movies',
  [switch] $SkipInstall,
  [switch] $SkipCopy
)
$ErrorActionPreference = 'Stop'
function Say($m) { Write-Host "[media-setup] $m" -ForegroundColor Cyan }
function Warn($m) { Write-Host "[media-setup] $m" -ForegroundColor Yellow }

$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
  [Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin -and -not $WhatIfPreference) { throw 'Run PowerShell as Administrator (winget installs services).' }
foreach ($tool in 'ssh', 'sftp') {
  if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) {
    throw "$tool is missing: Settings > System > Optional features > OpenSSH Client"
  }
}
$remote = "$OrinUser@$OrinHost"
$ArchivePath = $ArchivePath.TrimEnd('/')

# ── 1. the apps ──────────────────────────────────────────────────────────
# Package ids as winget lists them [VERIFY]: each is looked up first, and a missing one stops the
# script before anything is installed.
$apps = [ordered]@{
  'Jellyfin'    = 'Jellyfin.Server'
  'Sonarr'      = 'TeamSonarr.Sonarr'
  'Radarr'      = 'TeamRadarr.Radarr'
  'Prowlarr'    = 'TeamProwlarr.Prowlarr'
  'qBittorrent' = 'qBittorrent.qBittorrent'
}
if (-not $SkipInstall) {
  if (-not (Get-Command winget -ErrorAction SilentlyContinue)) { throw 'winget is missing (App Installer from the Microsoft Store).' }
  foreach ($name in $apps.Keys) {
    $id = $apps[$name]
    winget show --id $id --exact --accept-source-agreements *> $null
    if ($LASTEXITCODE -ne 0) { throw "winget has no package $id for ${name}: install $name by hand, then run with -SkipInstall" }
  }
  foreach ($name in $apps.Keys) {
    $id = $apps[$name]
    winget list --id $id --exact *> $null
    if ($LASTEXITCODE -eq 0) { Say "$name already installed"; continue }
    if ($PSCmdlet.ShouldProcess($name, "winget install $id")) {
      winget install --id $id --exact --silent --accept-package-agreements --accept-source-agreements
      if ($LASTEXITCODE -ne 0) { throw "winget couldn't install $name ($id)" }
    }
  }
  # Jellyfin listens on 8096; the TV, Kodi and Home Assistant reach it from the home network only.
  if (-not (Get-NetFirewallRule -DisplayName 'Jellyfin 8096 (home network)' -ErrorAction SilentlyContinue)) {
    if ($PSCmdlet.ShouldProcess('Windows Firewall', 'allow TCP 8096 from the local subnet')) {
      New-NetFirewallRule -DisplayName 'Jellyfin 8096 (home network)' -Direction Inbound -Protocol TCP -LocalPort 8096 `
        -RemoteAddress LocalSubnet -Action Allow -Profile Private, Domain | Out-Null
      Say 'Jellyfin port 8096 opened to the home network'
    }
  }
}

# ── 2. the films ─────────────────────────────────────────────────────────
function Remote-Stats {
  $out = ssh -o ConnectTimeout=10 $remote "find '$ArchivePath' -type f -printf '%s\n' | awk '{n++; b+=`$1} END {print n+0, b+0}'"
  if ($LASTEXITCODE -ne 0 -or -not $out) { throw "can't read $ArchivePath on the Orin over SSH" }
  $p = "$out".Trim() -split '\s+'
  [pscustomobject]@{ Files = [int64]$p[0]; Bytes = [int64]$p[1] }
}
function Local-Stats {
  $f = Get-ChildItem -LiteralPath $Library -Recurse -File -ErrorAction SilentlyContinue
  [pscustomobject]@{ Files = [int64]($f | Measure-Object).Count; Bytes = [int64](($f | Measure-Object Length -Sum).Sum) }
}
if (-not $SkipCopy) {
  $want = Remote-Stats
  $gb = [math]::Round($want.Bytes / 1GB, 1)
  Say "the Orin's archive: $($want.Files) files, $gb GB in $ArchivePath"
  $drive = Split-Path -Qualifier $Library
  $free = (Get-PSDrive ($drive.TrimEnd(':'))).Free
  if ($free -lt $want.Bytes * 1.05) { throw "$drive has $([math]::Round($free/1GB,1)) GB free; the archive needs $gb GB" }
  if ($PSCmdlet.ShouldProcess($Library, "copy $gb GB from $remote`:$ArchivePath")) {
    New-Item -ItemType Directory -Force -Path $Library | Out-Null
    $batch = New-TemporaryFile
    # get -a resumes a partial file; -R copies the whole folder. The files land in $Library\<folder name>.
    Set-Content -LiteralPath $batch -Encoding ascii -Value @("lcd `"$Library`"", "get -a -R `"$ArchivePath`"")
    $t0 = Get-Date
    sftp -b $batch $remote
    $rc = $LASTEXITCODE
    Remove-Item $batch
    if ($rc -ne 0) { throw 'the copy stopped (run the script again: it carries on where it stopped)' }
    $mins = [math]::Round(((Get-Date) - $t0).TotalMinutes, 1)
    $got = Local-Stats
    Say "copied in $mins min: $($got.Files) files, $([math]::Round($got.Bytes/1GB,1)) GB here"
    if ($got.Files -lt $want.Files -or $got.Bytes -lt $want.Bytes) {
      throw "fewer files or bytes here than on the Orin: run the script again before retiring anything"
    }
  }
}

# ── 3. what's left, by hand ──────────────────────────────────────────────
Say 'Done here. Left to do (docs/media-move.md has the detail):'
@(
  "Jellyfin (http://localhost:8096): finish the first-run wizard (your own login), then Dashboard > Libraries > Movies, add the folder under $Library, scan.",
  'Home Assistant: Settings > Devices & services > Jellyfin > Reconfigure to http://192.168.1.168:8096 with that login.',
  'Prowlarr (http://localhost:9696): System > Backup on the Orin''s Prowlarr, then Restore it here.',
  "Radarr (http://localhost:7878): root folder $Library, then Library Import; add Prowlarr and qBittorrent.",
  'Sonarr (http://localhost:8989): same, with the TV folder; add Prowlarr and qBittorrent.',
  'Then on the Orin: sudo bash deploy/v3/media-move.sh retire --dry-run, then without --dry-run.'
) | ForEach-Object { Write-Host "  - $_" }
