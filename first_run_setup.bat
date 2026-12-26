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
powershell -NoProfile -Command "Get-ChildItem 'python' -Filter 'python3*._pth' | ForEach-Object { (Get-Content $_.FullName) -replace '#import site','import site' | Set-Content -Encoding ASCII $_.FullName }"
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
echo installed>python\.requirements-installed
echo   Done.

echo.
echo ============================================
echo   [4/4] Clear previous session data?
echo ============================================
echo   Select Y if you are setting up a new PC
echo   and want to start fresh. This will clear:
echo     - LINE BOT settings
echo     - All photos, thumbnails and pickup codes
echo     - Background image, site icon, homepage text and announcement
echo     - Gallery and selfie settings, all photo templates
echo     - Custom uploaded fonts
echo     - ngrok token/domain/Traffic Policy and Cloudflare Tunnel settings
echo     - System settings (rate limits, IP allowlist, log level)
echo     - Admin accounts (a one-time password is generated on first launch)
echo.
echo   Select N to keep existing data.
echo ============================================
echo.
rem Unattended / CI: set PB_SETUP_CLEAR_DATA=Y or N to skip the prompt.
if /i "%PB_SETUP_CLEAR_DATA%"=="Y" goto :clear_data
if /i "%PB_SETUP_CLEAR_DATA%"=="N" goto :setup_done
choice /c YN /m "Clear previous data"
if %errorlevel%==1 goto :clear_data
goto :setup_done

:clear_data
echo.
echo Clearing previous session data...
if exist "backend\storage\line_config.json"    del /f /q "backend\storage\line_config.json"
if exist "backend\storage\ngrok_config.json"   del /f /q "backend\storage\ngrok_config.json"
if exist "backend\storage\accounts.json"       del /f /q "backend\storage\accounts.json"
if exist "backend\storage\gallery_config.json" del /f /q "backend\storage\gallery_config.json"
if exist "backend\storage\index_text.json"     del /f /q "backend\storage\index_text.json"
if exist "backend\storage\fonts_meta.json"     del /f /q "backend\storage\fonts_meta.json"
if exist "backend\storage\announcement_config.json" del /f /q "backend\storage\announcement_config.json"
if exist "backend\storage\selfie_config.json"  del /f /q "backend\storage\selfie_config.json"
if exist "backend\storage\templates.json"      del /f /q "backend\storage\templates.json"
if exist "backend\storage\system_settings.json" del /f /q "backend\storage\system_settings.json"
if exist "backend\storage\cloudflare_tunnel.json" del /f /q "backend\storage\cloudflare_tunnel.json"
if exist "backend\storage\tunnel_state.json" del /f /q "backend\storage\tunnel_state.json"
if exist "backend\storage\gallery_hidden.json" del /f /q "backend\storage\gallery_hidden.json"
if exist "backend\storage\photo_stats.json" del /f /q "backend\storage\photo_stats.json"
if exist "backend\storage\ngrok_traffic_policy.yml" del /f /q "backend\storage\ngrok_traffic_policy.yml"
if exist "backend\storage\favicon.ico"         del /f /q "backend\storage\favicon.ico"
if exist "backend\storage\bg\bg.jpg"           del /f /q "backend\storage\bg\bg.jpg"
if exist "backend\storage\bg\bg.webp"          del /f /q "backend\storage\bg\bg.webp"
del /f /q "backend\storage\incoming\*"         2>nul
del /f /q "backend\storage\thumbs\*"           2>nul
del /f /q "backend\storage\fonts\*"            2>nul
del /f /q "backend\storage\templates\*"        2>nul
del /f /q "backend\storage\damaged\*"          2>nul
powershell -NoProfile -Command "[IO.File]::WriteAllText([IO.Path]::GetFullPath('backend\storage\photo_codes.json'), '{}')"
echo   Done. Set PB_INITIAL_ADMIN_PASSWORD before first launch, or read the one-time password from backend\logs\initial-admin-password.txt.

:setup_done
echo.
echo ============================================
echo   Setup complete! Run start.bat to launch.
echo ============================================
echo.
pause
