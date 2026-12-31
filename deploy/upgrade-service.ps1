# Updates the packages of a Windows service host after new program files were put in place.
# Stop the service first, run this file, and start the service only after it says "Upgrade complete".
# It does not start the service and does not touch photos or settings. It can be run again at any time.
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root 'python\python.exe'
$tools = Join-Path $root 'backend\tools'
$lock = Join-Path $root 'backend\requirements.lock.txt'
$marker = Join-Path $root 'python\.requirements-installed'

function Stop-Upgrade([string]$reason) {
    Write-Host ''
    Write-Host "[ERROR] Upgrade NOT complete: $reason"
    Write-Host 'Do not start the service yet. Photos and settings were not changed.'
    Write-Host 'What to do next:'
    Write-Host '  1. Fix the reason shown above, then run deploy\upgrade-service.ps1 again. It is safe to repeat.'
    Write-Host '  2. To go back instead: restore the previous program files, run first_run_setup.bat and answer N'
    Write-Host '     at the last step to keep photos and settings, then start the service.'
    exit 1
}

function Invoke-Python([string[]]$arguments) {
    # pip writes warnings to stderr; only the exit code decides
    $ErrorActionPreference = 'Continue'
    & $python $arguments | Out-Host
    return $LASTEXITCODE
}

try {
    if (-not (Test-Path -LiteralPath $python)) { Stop-Upgrade 'python\python.exe is missing. Run first_run_setup.bat first.' }

    # Windows cannot replace files that are in use. Another account's processes only show their path to an administrator.
    $running = @(Get-CimInstance Win32_Process -Filter "Name = 'python.exe'")
    $target = [IO.Path]::GetFullPath($python)
    if (@($running | Where-Object { $_.ExecutablePath -and [IO.Path]::GetFullPath($_.ExecutablePath) -eq $target }).Count) {
        Stop-Upgrade 'the service, or another program using python\python.exe, is still running. Stop it first.'
    }
    if (@($running | Where-Object { -not $_.ExecutablePath }).Count) {
        Stop-Upgrade 'cannot tell whether the service is stopped. Run this file as Administrator.'
    }

    Write-Host '[1/3] Installing the locked packages...'
    # Without the marker start.bat installs again, so a failed upgrade never looks finished
    if (Test-Path -LiteralPath $marker) { Remove-Item -LiteralPath $marker -Force }
    if ((Invoke-Python @('-m', 'pip', 'install', '--require-hashes', '-r', $lock, '--no-warn-script-location')) -ne 0) {
        Stop-Upgrade 'the packages could not be installed. Check the message above, the internet connection and free disk space.'
    }

    Write-Host '[2/3] Removing packages that are no longer used...'
    if ((Invoke-Python @((Join-Path $tools 'remove_retired_packages.py'))) -ne 0) {
        Stop-Upgrade 'an old package is still installed. The message above says what to do.'
    }

    Write-Host '[3/3] Checking the Python that the service uses...'
    if ((Invoke-Python @((Join-Path $tools 'check_environment.py'))) -ne 0) {
        Stop-Upgrade 'the installed packages do not match this version. See the list above.'
    }
    Copy-Item -LiteralPath $lock -Destination $marker
} catch {
    Stop-Upgrade $_.Exception.Message
}
Write-Host ''
Write-Host 'Upgrade complete. Start the service now.'
exit 0
