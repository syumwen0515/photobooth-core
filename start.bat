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
    if errorlevel 1 exit /b 1
    echo installed>"%INSTALL_MARKER%"
)

cd backend
..\python\python.exe -m uvicorn app.main:app --no-proxy-headers --host 0.0.0.0 --port %PORT%
cd /d "%~dp0"

echo.
echo Server stopped.
pause
