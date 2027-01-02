$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root 'python\python.exe'
if (-not (Test-Path -LiteralPath $python)) {
    throw 'Embedded Python is missing. Run first_run_setup.bat before starting the service.'
}
# Only checks, never installs: a service must be able to start without the internet. deploy\upgrade-service.ps1 does the installing.
& $python (Join-Path $root 'backend\tools\check_environment.py')
if ($LASTEXITCODE -ne 0) {
    throw 'The installed packages do not match this version, so the service was not started. Run deploy\upgrade-service.ps1, then start the service again.'
}
$port = if ($env:PORT) { $env:PORT } else { '8000' }
Set-Location -LiteralPath (Join-Path $root 'backend')
# A stop waits at most 10 seconds for open downloads, then shuts down normally. The supervisor must wait longer: see deploy\README.md.
& $python -m uvicorn app.main:app --no-proxy-headers --workers 1 --host 127.0.0.1 --port $port --timeout-graceful-shutdown 10
exit $LASTEXITCODE
