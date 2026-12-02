$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root 'python\python.exe'
if (-not (Test-Path -LiteralPath $python)) {
    throw 'Embedded Python is missing. Run first_run_setup.bat before starting the service.'
}
$port = if ($env:PORT) { $env:PORT } else { '8000' }
Set-Location -LiteralPath (Join-Path $root 'backend')
& $python -m uvicorn app.main:app --no-proxy-headers --workers 1 --host 127.0.0.1 --port $port
exit $LASTEXITCODE
