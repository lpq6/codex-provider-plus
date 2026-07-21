param(
  [int]$AdminPort = 17856,
  [int]$RelayPort = 17857,
  [int]$DebugPort = 19229,
  [switch]$NoBrowser,
  [switch]$SelfTest,
  [switch]$LiveInjectTest,
  [switch]$KeepExistingCodex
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

function Get-CodexAppUserModelId {
  $package = Get-AppxPackage -Name 'OpenAI.Codex' -ErrorAction SilentlyContinue | Select-Object -First 1
  if (-not $package) {
    throw 'OpenAI Codex Store package was not found; ChatGPT was left running.'
  }
  if ($package.Status -ne 'Ok') {
    throw "OpenAI Codex package status is '$($package.Status)'; ChatGPT was left running."
  }
  return "$($package.PackageFamilyName)!App"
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

if (-not $SelfTest -and -not $LiveInjectTest -and -not $KeepExistingCodex) {
  $appUserModelId = Get-CodexAppUserModelId
  Write-Host "Validated Codex package: $appUserModelId"
  Get-Process -Name 'ChatGPT' -ErrorAction SilentlyContinue | Stop-Process -Force
  Start-Sleep -Milliseconds 800
}

$argsList = @(
  $Relay,
  '--admin-port', [string]$AdminPort,
  '--relay-port', [string]$RelayPort
)
if ($SelfTest) {
  $argsList += '--self-test'
} elseif ($LiveInjectTest) {
  $argsList += @('--live-inject-test', '--debug-port', [string]$DebugPort)
} else {
  $argsList += @('--launch-codex', '--debug-port', [string]$DebugPort)
}
if ($NoBrowser) { $argsList += '--no-browser' }

if ($SelfTest) {
  Write-Host "Running Codex Provider Plus safe self-test"
} elseif ($LiveInjectTest) {
  Write-Host "Running Codex Provider Plus live native injection test"
} else {
  Write-Host "Starting Codex Provider Plus with AUMID/CDP model injection"
}
Write-Host "Admin UI:      http://127.0.0.1:$AdminPort/"
Write-Host "Relay API:     http://127.0.0.1:$RelayPort/v1"
if (-not $SelfTest) {
  Write-Host "Debug/CDP:     http://127.0.0.1:$DebugPort/"
  Write-Host "Injection:     native Codex model selector whitelist"
}
Write-Host "Script:        $Relay"

$previousCodexHome = $env:CODEX_PROVIDER_PLUS_CODEX_HOME
$testCodexHome = $null
if ($SelfTest -or $LiveInjectTest) {
  $testCodexHome = Join-Path ([System.IO.Path]::GetTempPath()) ("codex-provider-plus-test-" + [guid]::NewGuid().ToString('N'))
  New-Item -ItemType Directory -Force -Path $testCodexHome | Out-Null
  $env:CODEX_PROVIDER_PLUS_CODEX_HOME = $testCodexHome
}

try {
  & $python @argsList
} finally {
  if ($SelfTest -or $LiveInjectTest) {
    if ($null -eq $previousCodexHome) {
      Remove-Item Env:CODEX_PROVIDER_PLUS_CODEX_HOME -ErrorAction SilentlyContinue
    } else {
      $env:CODEX_PROVIDER_PLUS_CODEX_HOME = $previousCodexHome
    }
    if ($testCodexHome -and (Test-Path -LiteralPath $testCodexHome)) {
      Remove-Item -LiteralPath $testCodexHome -Recurse -Force -ErrorAction SilentlyContinue
    }
  }
}
