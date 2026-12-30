@echo off
cd /d "%~dp0"

if not defined PORT set PORT=8000

if not exist "python\python.exe" (
    echo [ERROR] Python runtime not found.
    echo Please run first_run_setup.bat first.
    pause
    exit /b 1
)

echo ============================================
echo   Photobooth Backend
echo ============================================
echo.
echo Open browser at: http://localhost:%PORT%
echo Press Ctrl+C to stop.
echo ============================================
echo.

set REQUIREMENTS_FILE=backend\requirements.lock.txt
set INSTALL_MARKER=python\.requirements-installed
powershell -NoProfile -Command "if (!(Test-Path '%INSTALL_MARKER%') -or (Get-Item '%REQUIREMENTS_FILE%').LastWriteTime -gt (Get-Item '%INSTALL_MARKER%').LastWriteTime) { exit 1 }"
if errorlevel 1 (
    echo Installing locked dependencies...>&2
    python\python.exe -m pip install --require-hashes -r "%REQUIREMENTS_FILE%" --no-warn-script-location
    if errorlevel 1 goto :install_failed
    echo installed>"%INSTALL_MARKER%"
)

rem Checked on every start: the marker only says that the locked packages are installed, not that old ones are gone
python\python.exe backend\tools\remove_retired_packages.py
if errorlevel 1 goto :retired_failed

cd backend
..\python\python.exe -m uvicorn app.main:app --no-proxy-headers --workers 1 --host 0.0.0.0 --port %PORT%
cd /d "%~dp0"

echo.
echo Server stopped. If it stopped right after starting, the reason is shown above.
pause
exit /b 0

:retired_failed
echo.
echo [ERROR] The old package bleach could not be removed. The reason is shown above.
echo If another package still needs bleach, uninstall that package, then run start.bat again.
echo Photos and settings were not changed.
pause
exit /b 1

:install_failed
echo.
echo [ERROR] Package installation failed. The reason is shown above.
echo.
echo What to do next:
echo   1. Check the internet connection and free disk space, then run start.bat again.
echo   2. If the message says "No module named pip", run first_run_setup.bat
echo      and choose N at the last step to keep photos and settings.
echo.
echo Photos and settings were not changed.
pause
exit /b 1
