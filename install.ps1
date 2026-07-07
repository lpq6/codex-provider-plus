param(
  [string]$InstallDir = (Join-Path $env:USERPROFILE '.codex'),
  [switch]$NoBackup
)

$ErrorActionPreference = 'Stop'

$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$InstallDir = [System.IO.Path]::GetFullPath($InstallDir)
$ProviderDir = Join-Path $InstallDir 'provider-plus'
$BackupStamp = Get-Date -Format 'yyyyMMdd-HHmmss'

function Copy-WithBackup {
  param(
    [Parameter(Mandatory = $true)][string]$Source,
    [Parameter(Mandatory = $true)][string]$Destination
  )

  if ((Test-Path -LiteralPath $Destination -PathType Leaf) -and -not $NoBackup) {
    Copy-Item -LiteralPath $Destination -Destination "$Destination.bak.$BackupStamp" -Force
  }
  Copy-Item -LiteralPath $Source -Destination $Destination -Force
}

New-Item -ItemType Directory -Force -Path $InstallDir, $ProviderDir | Out-Null

Copy-WithBackup -Source (Join-Path $Root 'provider-plus\relay.py') -Destination (Join-Path $ProviderDir 'relay.py')
Copy-WithBackup -Source (Join-Path $Root 'provider-plus\profiles.example.json') -Destination (Join-Path $ProviderDir 'profiles.example.json')
Copy-WithBackup -Source (Join-Path $Root 'scripts\codex-provider-plus.ps1') -Destination (Join-Path $InstallDir 'codex-provider-plus.ps1')
Copy-WithBackup -Source (Join-Path $Root 'scripts\codex-provider-plus-codex.ps1') -Destination (Join-Path $InstallDir 'codex-provider-plus-codex.ps1')
Copy-WithBackup -Source (Join-Path $Root 'bin\codex-provider-plus.cmd') -Destination (Join-Path $InstallDir 'codex-provider-plus.cmd')
Copy-WithBackup -Source (Join-Path $Root 'bin\codex-provider-plus-codex.cmd') -Destination (Join-Path $InstallDir 'codex-provider-plus-codex.cmd')

$ProfilesPath = Join-Path $ProviderDir 'profiles.json'
if (-not (Test-Path -LiteralPath $ProfilesPath)) {
  Write-Host "No profiles.json found. Create profiles in the UI or copy profiles.example.json manually."
} else {
  Write-Host "Existing profiles.json preserved: $ProfilesPath"
}

Write-Host "Installed Codex Provider Plus to $InstallDir"
Write-Host "Launch: $InstallDir\codex-provider-plus.cmd"
Write-Host "Launch with native Codex UI injection: $InstallDir\codex-provider-plus-codex.cmd"
