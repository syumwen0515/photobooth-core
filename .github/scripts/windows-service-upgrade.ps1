# CI only: the Windows service upgrade, on a machine that is thrown away afterwards.
# The service runs as SYSTEM from the Task Scheduler, like a real supervisor, never from this console.
$ErrorActionPreference = 'Continue'
$root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
Set-Location $root
$python = Join-Path $root 'python\python.exe'
$marker = 'python\.requirements-installed'
$port = 8771
$task = 'photobooth-ci'

function Step($name) { Write-Host "`n===== $name =====" }
function Assert($condition, $message) { if (-not $condition) { throw "FAILED: $message" } ; Write-Host "ok: $message" }
function Run($log, $command) {
    cmd /c "$command > $log 2>&1 < nul"
    $code = $LASTEXITCODE
    Get-Content $log -Tail 12 | Out-Host
    return $code
}
function Upgrade($log) { Run $log 'powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File deploy\upgrade-service.ps1' }
function Has($log, $text) { [bool](Select-String -Path $log -SimpleMatch $text -Quiet) }
function Installed($package) {
    & $python -c "import sys; from importlib import metadata; sys.exit('$package' not in {(d.metadata['Name'] or '').lower() for d in metadata.distributions()})"
    return $LASTEXITCODE -eq 0
}
function Pip([string[]]$arguments) {
    & $python -m pip $arguments --quiet | Out-Host
    if ($LASTEXITCODE -ne 0) { throw "pip $arguments failed" }
}
function Listener { Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1 }
function Stop-Service-Task {
    $listener = Listener
    Stop-ScheduledTask -TaskName $task -ErrorAction SilentlyContinue
    if ($listener) { taskkill /T /F /PID $listener.OwningProcess | Out-Null }
    for ($i = 0; $i -lt 30 -and (@(Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" | Where-Object ExecutablePath -eq $python).Count); $i++) { Start-Sleep 1 }
}
function Start-Service-Task {
    # True when the service answers; false when start-service.ps1 ended without starting it
    Remove-Item svc.log -ErrorAction SilentlyContinue
    Start-ScheduledTask -TaskName $task
    for ($i = 0; $i -lt 90; $i++) {
        Start-Sleep 1
        try {
            if ((Invoke-WebRequest -UseBasicParsing "http://127.0.0.1:$port/health/ready" -TimeoutSec 5).StatusCode -eq 200) { return $true }
        } catch {}
        if ($i -gt 3 -and (Get-ScheduledTask -TaskName $task).State -ne 'Running') { break }
    }
    Get-Content svc.log -Tail 15 -ErrorAction SilentlyContinue | Out-Host
    return $false
}
function Assert-Service-Works($name) {
    Assert (Start-Service-Task) "$name - the service starts"
    $listener = Listener
    Assert ($listener.LocalAddress -eq '127.0.0.1') "$name - it only listens on this PC"
    $process = Get-CimInstance Win32_Process -Filter "ProcessId = $($listener.OwningProcess)"
    Assert ($process.ExecutablePath -eq $python) "$name - it runs with python\python.exe"
    Assert (Has svc.log 'Environment OK') "$name - the environment was checked before the start"
    Assert (-not (Has svc.log 'Collecting')) "$name - nothing was installed at the start"
}
function Assert-Refused($name, $text) {
    Assert (-not (Start-Service-Task)) "$name - the service does not start"
    Assert (Has svc.log $text) "$name - the log says: $text"
    Assert (Has svc.log 'upgrade-service.ps1') "$name - the log says what to run"
}
function Assert-Upgraded($name) {
    $code = Upgrade upgrade.log
    Assert ($code -eq 0 -and (Has upgrade.log 'Upgrade complete')) "$name - the upgrade succeeds"
    Assert ((Installed 'nh3') -and -not (Installed 'bleach') -and -not (Installed 'webencodings')) "$name - nh3 is installed, bleach and webencodings are gone"
    Assert ((Get-FileHash $marker).Hash -eq (Get-FileHash 'backend\requirements.lock.txt').Hash) "$name - the marker matches the lock file"
}
function Assert-Upgrade-Fails($name, $text) {
    $code = Upgrade failed.log
    Assert ($code -ne 0) "$name - the exit code is not 0"
    Assert (-not (Has failed.log 'Upgrade complete')) "$name - it is not reported as complete"
    Assert ((Has failed.log 'Upgrade NOT complete') -and (Has failed.log $text) -and (Has failed.log 'To go back instead')) "$name - the reason and the way back are shown"
}
function Install-Old-Version {
    # What a host of the previous version looks like: its lock file installed, no nh3, and a marker that is newer than the new lock file
    & $python -m pip uninstall --yes nh3 --quiet | Out-Host
    Pip @('install', '--require-hashes', '-r', 'old.lock.txt', '--no-warn-script-location')
    Set-Content $marker 'installed'
    Assert ((Installed 'bleach') -and -not (Installed 'nh3')) 'the old environment is in place'
}

$command = "/c cd /d `"$root`" && set PORT=$port&& set PB_INITIAL_ADMIN_PASSWORD=ci-only-password-not-secret&& " +
    'powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File deploy\start-service.ps1 > svc.log 2>&1'
Register-ScheduledTask -TaskName $task -User 'SYSTEM' -RunLevel Highest -Action (New-ScheduledTaskAction -Execute 'cmd.exe' -Argument $command) | Out-Null

try {
    Step '1. New host'
    Assert-Upgrade-Fails 'no packages and no pip yet' 'could not be installed'
    $env:PB_SETUP_CLEAR_DATA = 'N'
    Assert ((Run setup.log 'first_run_setup.bat') -eq 0) 'first_run_setup.bat succeeds'
    Assert-Upgraded 'new host'
    Assert-Service-Works 'new host'

    Step '7a. The upgrade refuses while the service is running'
    Assert-Upgrade-Fails 'service running' 'still running'
    Assert ((Invoke-WebRequest -UseBasicParsing "http://127.0.0.1:$port/health/ready" -TimeoutSec 5).StatusCode -eq 200) 'the running service was not disturbed'
    Stop-Service-Task

    Step '2. Host of the previous version with bleach'
    Pip @('install', 'toolz==1.0.0')  # a package of the owner that this project does not use
    Install-Old-Version
    Assert-Refused 'before the upgrade' 'nh3 0.3.8 is missing'
    Assert (Has svc.log 'bleach must not be installed') 'before the upgrade - bleach is reported'
    Assert-Upgraded 'previous version'
    Assert (Installed 'toolz') 'packages of the owner are kept'
    Assert-Service-Works 'previous version'
    Stop-Service-Task

    Step '3 and 4. The marker says installed, but nh3 is missing'
    Pip @('uninstall', '--yes', 'nh3')
    Assert ((Get-FileHash $marker).Hash -eq (Get-FileHash 'backend\requirements.lock.txt').Hash) 'the marker looks finished'
    Assert-Refused 'nh3 missing' 'nh3 0.3.8 is missing'
    Assert-Upgraded 'nh3 missing'

    Step '5. Only bleach is left behind'
    Pip @('install', 'bleach==6.4.0', 'webencodings==0.6.1')
    Assert-Refused 'bleach left behind' 'bleach must not be installed'
    Assert-Upgraded 'bleach left behind'

    Step '6. Repeated upgrade'
    $before = & $python -m pip freeze
    Assert-Upgraded 'second time'
    Assert (-not (Compare-Object $before (& $python -m pip freeze))) 'the second upgrade changes nothing'

    Step '7b. The packages cannot be downloaded'
    Pip @('uninstall', '--yes', 'nh3')
    $env:PIP_INDEX_URL = 'http://127.0.0.1:9/'; $env:PIP_NO_CACHE_DIR = '1'; $env:PIP_RETRIES = '0'
    Assert-Upgrade-Fails 'no download' 'could not be installed'
    Remove-Item Env:PIP_INDEX_URL, Env:PIP_NO_CACHE_DIR, Env:PIP_RETRIES
    Assert (-not (Test-Path $marker)) 'no download - the marker is gone'
    Assert-Refused 'no download' 'nh3 0.3.8 is missing'

    Step '7c. A package of the owner still needs bleach'
    Pip @('install', 'bleach==6.4.0', 'webencodings==0.6.1')
    $fake = 'python\Lib\site-packages\ci_needs_bleach-1.0.dist-info'
    New-Item -ItemType Directory $fake | Out-Null
    Set-Content "$fake\METADATA" "Metadata-Version: 2.1`nName: ci-needs-bleach`nVersion: 1.0`nRequires-Dist: bleach"
    Assert-Upgrade-Fails 'bleach still needed' 'still needed by ci-needs-bleach'
    Assert ((Installed 'bleach') -and (Installed 'webencodings') -and (Installed 'ci-needs-bleach')) 'nothing that the owner needs was removed'
    Assert (-not (Test-Path $marker)) 'bleach still needed - the marker is gone'
    Remove-Item -Recurse $fake
    Assert-Upgraded 'after fixing the reason'

    Step '8. Start without the internet'
    Set-NetFirewallProfile -All -Enabled True
    New-NetFirewallRule -DisplayName $task -Direction Outbound -Action Block -Program $python | Out-Null
    & $python -c "import urllib.request; urllib.request.urlopen('https://pypi.org/simple/', timeout=10)" 2>&1 | Out-Null
    Assert ($LASTEXITCODE -ne 0) 'this Python cannot reach the internet'
    Assert-Service-Works 'offline'
    Write-Host "`nAll service upgrade checks passed."
} finally {
    Stop-Service-Task
    Remove-NetFirewallRule -DisplayName $task -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $task -Confirm:$false -ErrorAction SilentlyContinue
}
exit 0
