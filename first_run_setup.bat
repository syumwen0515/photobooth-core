@echo off
cd /d "%~dp0"

echo ============================================
echo   Photobooth - First Run Setup
echo ============================================
echo.

if not exist "python\python.exe" (
    echo [ERROR] python\python.exe not found.
    echo.
    echo Steps to fix:
    echo   1. Go to https://www.python.org/downloads/windows/
    echo   2. Download "Windows embeddable package (64-bit)"
    echo   3. Unzip and copy all files into the python\ folder
    echo.
    pause
    exit /b 1
)

python\python.exe -c "import sys; sys.exit(sys.version_info < (3, 12))"
if errorlevel 1 (
    echo [ERROR] Python 3.12 or newer, 64-bit, is required. The python\ folder has another version or is incomplete.
    echo Download "Windows embeddable package (64-bit)" again and replace the files in python\.
    pause
    exit /b 1
)

echo [1/4] Enabling pip support...
rem The embeddable Python ignores the current folder, so "python -m app.xxx" needs backend\ listed in the ._pth file
powershell -NoProfile -Command "Get-ChildItem 'python' -Filter 'python3*._pth' | ForEach-Object { $lines = @((Get-Content $_.FullName) -replace '#import site','import site'); if ($lines -notcontains '..\backend') { $lines += '..\backend' }; $lines | Set-Content -Encoding ASCII $_.FullName }"
if %errorlevel% neq 0 (
    echo [ERROR] Failed to patch ._pth file.
    pause
    exit /b 1
)
echo   Done.

echo [2/4] Downloading and installing pip...
powershell -NoProfile -Command "Invoke-WebRequest -Uri 'https://bootstrap.pypa.io/get-pip.py' -OutFile 'get-pip.py'"
if not exist "get-pip.py" (
    echo [ERROR] Failed to download get-pip.py. Check network connection.
    pause
    exit /b 1
)
python\python.exe get-pip.py --quiet
if errorlevel 1 (
    del get-pip.py
    echo [ERROR] Failed to install pip. The reason is shown above.
    echo Check the internet connection and free disk space, then run this file again.
    pause
    exit /b 1
)
del get-pip.py
echo   Done.

echo [3/4] Installing dependencies...
python\python.exe -m pip install --require-hashes -r backend\requirements.lock.txt --no-warn-script-location
if %errorlevel% neq 0 (
    echo [ERROR] Package installation failed. The reason is shown above.
    echo Check the internet connection and free disk space, then run this file again.
    echo Photos and settings were not changed.
    pause
    exit /b 1
)
python\python.exe backend\tools\remove_retired_packages.py
if errorlevel 1 (
    echo [ERROR] An old package could not be removed. The reason is shown above.
    echo Stop the photobooth service if it is running, uninstall any package that still needs bleach, then run this file again.
    echo Photos and settings were not changed.
    pause
    exit /b 1
)
echo installed>python\.requirements-installed
echo   Done.

echo.
echo ============================================
echo   [4/4] Clear previous session data?
echo ============================================
echo   Answer Y to set up a new PC and start fresh. This will clear:
echo     - LINE BOT settings
echo     - All photos, thumbnails and pickup codes
echo     - Background image, site icon, homepage text and announcement
echo     - Gallery and selfie settings, all photo templates
echo     - Custom uploaded fonts
echo     - ngrok token/domain/Traffic Policy and Cloudflare Tunnel settings
echo     - System settings (rate limits, IP allowlist, log level)
echo     - Admin accounts (a one-time password is generated on first launch)
echo   Not cleared: two-step verification key, logs, backups and data kept
echo   from before a restore.
echo.
echo   Answer N to keep existing data.
echo.
echo   Stop the photobooth service first (close the start.bat window).
echo ============================================
echo.
rem The clearing itself is done by backend\app\clear_data.py, which holds the same storage lock as the
rem service from the first check to the last delete. Never delete files in backend\storage from this file.
rem Unattended / CI: set PB_SETUP_CLEAR_DATA=Y or N to skip the prompt. The safety checks still apply.
rem Data last used by a version from before 2026-12-27: also set PB_SETUP_SERVICE_STOPPED=Y after
rem checking that the old service is stopped.
set CLEAR_OPTIONS=
if /i "%PB_SETUP_CLEAR_DATA%"=="N" goto :setup_done
if /i "%PB_SETUP_CLEAR_DATA%"=="Y" set CLEAR_OPTIONS=--yes
if /i "%PB_SETUP_SERVICE_STOPPED%"=="Y" set CLEAR_OPTIONS=%CLEAR_OPTIONS% --service-stopped
echo.
rem Without --yes the program shows the folder and asks for Y or N itself.
cd backend
..\python\python.exe -X utf8 -m app.clear_data %CLEAR_OPTIONS%
set CLEAR_RESULT=%errorlevel%
cd ..
echo.
if "%CLEAR_RESULT%"=="0" goto :cleared
if "%CLEAR_RESULT%"=="3" goto :setup_done
echo [ERROR] The data was not cleared, or not completely. The reason is shown above.
echo Setup itself is complete. Fix the problem and run this file again to clear the data,
echo or run start.bat to continue with the data that is still there.
pause
exit /b 1

:cleared
echo   Data cleared. Set PB_INITIAL_ADMIN_PASSWORD before first launch, or read the one-time password from backend\logs\initial-admin-password.txt.

:setup_done
echo.
echo ============================================
echo   Setup complete! Run start.bat to launch.
echo ============================================
echo.
pause
exit /b 0
