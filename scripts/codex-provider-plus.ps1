param(
  [int]$AdminPort = 17856,
  [int]$RelayPort = 17857,
  [switch]$NoBrowser,
  [switch]$InitOnly
)

$ErrorActionPreference = 'Stop'

function Find-Relay {
  $scriptDir = Split-Path -Parent $MyInvocation.ScriptName
  $candidates = @(
    (Join-Path $scriptDir 'provider-plus\relay.py'),
    (Join-Path (Join-Path $scriptDir '..') 'provider-plus\relay.py'),
    (Join-Path $env:USERPROFILE '.codex\provider-plus\relay.py')
  )

  foreach ($candidate in $candidates) {
    $resolved = Resolve-Path -LiteralPath $candidate -ErrorAction SilentlyContinue
    if ($resolved -and (Test-Path -LiteralPath $resolved.Path -PathType Leaf)) {
      return $resolved.Path
    }
  }

  throw "Missing provider-plus relay.py. Run install.ps1 or launch from the repository checkout."
}

$Relay = Find-Relay

$pythonCandidates = @()
if ($env:PYTHON) { $pythonCandidates += $env:PYTHON }
$pythonCandidates += @('python', 'py')

$python = $null
foreach ($candidate in $pythonCandidates) {
  try {
    $cmd = Get-Command $candidate -ErrorAction Stop
    $python = $cmd.Source
    break
  } catch {
  }
}

if (-not $python) {
  throw 'Python was not found. Install Python or set PYTHON to python.exe.'
}

$argsList = @($Relay, '--admin-port', [string]$AdminPort, '--relay-port', [string]$RelayPort)
if ($NoBrowser) { $argsList += '--no-browser' }
if ($InitOnly) { $argsList += '--init-only' }

Write-Host "Starting Codex Provider Plus"
Write-Host "Admin UI: http://127.0.0.1:$AdminPort/"
Write-Host "Relay API: http://127.0.0.1:$RelayPort/v1"
Write-Host "Script:   $Relay"

& $python @argsList
