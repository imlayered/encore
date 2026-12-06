# Installs the encore coding agent on Windows and pairs it with your dashboard.
#
#   $env:ENCORE_SERVER='https://YOUR-ENCORE'; $env:ENCORE_CODE='ABCD-EFGH'; irm https://YOUR-ENCORE/agent/install.ps1 | iex
#
# Optional: $env:ENCORE_NAME (dashboard name), $env:ENCORE_ROOTS (folders the agent may use, separated by ';'),
#           $env:ENCORE_READ_ONLY='1', $env:ENCORE_NO_SERVICE='1' (don't start at login).
$ErrorActionPreference = 'Stop'

$server = $env:ENCORE_SERVER
$code = $env:ENCORE_CODE
if (-not $server) { throw 'Set $env:ENCORE_SERVER to your encore dashboard address first.' }
if (-not $code) { throw 'Set $env:ENCORE_CODE to the pairing code from the dashboard first.' }
$server = $server.TrimEnd('/')

# Find Python 3.8+ (the py launcher first; the Microsoft Store alias "python" may be a stub).
$py = $null; $pyArgs = @()
foreach ($cand in @(@('py', '-3'), @('python'), @('python3'))) {
  $exe = Get-Command $cand[0] -ErrorAction SilentlyContinue
  if (-not $exe) { continue }
  $rest = @($cand | Select-Object -Skip 1)
  try {
    & $exe.Source @rest -c 'import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)' 2>$null
    if ($LASTEXITCODE -eq 0) { $py = $exe.Source; $pyArgs = $rest; break }
  } catch { }
}
if (-not $py) {
  Write-Host 'Python 3.8 or newer is required. Install it, then run this command again:'
  Write-Host '  winget install -e --id Python.Python.3.13'
  Write-Host '  (or download it from https://www.python.org/downloads/ and tick "Add python.exe to PATH")'
  return
}

$dir = Join-Path $env:LOCALAPPDATA 'encore-agent'
New-Item -ItemType Directory -Force -Path $dir | Out-Null
$script = Join-Path $dir 'encore_agent.py'
Write-Host "Downloading the agent from $server/agent/encore_agent.py"
Invoke-WebRequest -UseBasicParsing -Uri "$server/agent/encore_agent.py" -OutFile $script

$pair = @('pair', '--server', $server, '--code', $code)
if ($env:ENCORE_NAME) { $pair += @('--name', $env:ENCORE_NAME) }
if ($env:ENCORE_ROOTS) { foreach ($r in $env:ENCORE_ROOTS.Split(';')) { if ($r) { $pair += @('--root', $r) } } }
if ($env:ENCORE_READ_ONLY -eq '1') { $pair += '--read-only' }
& $py @pyArgs $script @pair
if ($LASTEXITCODE -ne 0) { throw 'Pairing failed.' }

if ($env:ENCORE_NO_SERVICE -eq '1') {
  Write-Host "Start it with: $py $($pyArgs -join ' ') `"$script`" run"
} else {
  & $py @pyArgs $script install-service
}
Write-Host 'Done. The device now shows up under Coding agents in your dashboard.'
