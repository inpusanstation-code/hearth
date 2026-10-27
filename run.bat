@echo off
setlocal
cd /d "%~dp0"

rem Keep this file ASCII-only with CRLF line endings. Korean text or LF endings make cmd misread the lines.
rem The console window closes right away; everything goes to logs\app.log (errors also to logs\error.log).

if not exist "%~dp0logs" mkdir "%~dp0logs"
set "LOG_FILE=%~dp0logs\app.log"
set "ERR_LOG_FILE=%~dp0logs\error.log"

if not exist "%LOG_FILE%" type nul > "%LOG_FILE%"
if not exist "%ERR_LOG_FILE%" type nul > "%ERR_LOG_FILE%"

echo. >> "%LOG_FILE%"
echo ========================================================= >> "%LOG_FILE%"
echo [%DATE% %TIME%] Hearth - Auto Launcher >> "%LOG_FILE%"
echo ========================================================= >> "%LOG_FILE%"

where uv >nul 2>nul
if not errorlevel 1 goto :sync_env

if exist "%~dp0.venv\Scripts\pythonw.exe" goto :check_webview2

echo [%DATE% %TIME%] [INFO] Installing uv package manager... >> "%LOG_FILE%"
echo uv is not installed on this PC. Installing it first (needs internet)...
powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://astral.sh/uv/install.ps1 | iex" >> "%LOG_FILE%" 2>> "%ERR_LOG_FILE%"
set "PATH=%USERPROFILE%\.local\bin;%USERPROFILE%\.cargo\bin;%PATH%"
where uv >nul 2>nul
if not errorlevel 1 goto :sync_env
echo [%DATE% %TIME%] [ERROR] Could not install uv. >> "%ERR_LOG_FILE%"
echo Could not install uv. Check the internet connection, or run this in PowerShell and try again:
echo   powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
pause
exit /b 1

:sync_env
echo [%DATE% %TIME%] [1/3] Syncing Python virtual environment and packages... >> "%LOG_FILE%"
uv sync >> "%LOG_FILE%" 2>&1
if not errorlevel 1 goto :check_webview2

echo [%DATE% %TIME%] [ERROR] uv sync failed with exit code %ERRORLEVEL%. >> "%ERR_LOG_FILE%"
echo [%DATE% %TIME%] [ERROR] uv sync failed with exit code %ERRORLEVEL%. >> "%LOG_FILE%"
if exist "%~dp0.venv\Scripts\pythonw.exe" goto :check_webview2
if exist "%~dp0.venv\Scripts\python.exe" goto :check_webview2
echo uv sync failed. See logs\app.log for details.
pause
exit /b 1

:check_webview2
rem Server-only mode has no window, so it does not need WebView2.
echo %* | find /i "--server-only" >nul
if not errorlevel 1 goto :start_app
call :ensure_webview2
if errorlevel 1 exit /b 1

:start_app
echo [%DATE% %TIME%] [3/3] Starting app in background... >> "%LOG_FILE%"
if exist "%~dp0.venv\Scripts\pythonw.exe" goto :launch_pythonw
if exist "%~dp0.venv\Scripts\python.exe" goto :start_app_python

echo [%DATE% %TIME%] [ERROR] Python executable not found in .venv\Scripts. >> "%ERR_LOG_FILE%"
echo [%DATE% %TIME%] [ERROR] Python executable not found in .venv\Scripts. >> "%LOG_FILE%"
exit /b 1

:launch_pythonw
if "%~1"=="" goto :launch_pythonw_noargs
powershell -NoProfile -WindowStyle Hidden -Command "Start-Process -FilePath '%~dp0.venv\Scripts\pythonw.exe' -ArgumentList '\"%~dp0start.py\" %*' -WorkingDirectory '%~dp0'" >> "%LOG_FILE%" 2>> "%ERR_LOG_FILE%"
exit /b 0

:launch_pythonw_noargs
powershell -NoProfile -WindowStyle Hidden -Command "Start-Process -FilePath '%~dp0.venv\Scripts\pythonw.exe' -ArgumentList '\"%~dp0start.py\"' -WorkingDirectory '%~dp0'" >> "%LOG_FILE%" 2>> "%ERR_LOG_FILE%"
exit /b 0

:start_app_python
start "" /b "%~dp0.venv\Scripts\python.exe" "%~dp0start.py" %* >> "%LOG_FILE%" 2>> "%ERR_LOG_FILE%"
exit /b 0

:ensure_webview2
rem The window is drawn by Microsoft Edge WebView2. Windows 11 has it; some Windows 10 PCs do not.
rem Without it pywebview silently falls back to the old IE engine and the screen breaks.
rem If missing, download Microsoft's official installer (about 2 MB) and install it silently (no admin rights needed).
echo [%DATE% %TIME%] [2/3] Checking Microsoft Edge WebView2 Runtime... >> "%LOG_FILE%"
call :has_webview2
if not errorlevel 1 exit /b 0
echo Microsoft Edge WebView2 Runtime is missing. Installing it (needs internet, 1-2 minutes)...
echo [%DATE% %TIME%] [INFO] Installing WebView2 Runtime... >> "%LOG_FILE%"
set "WV2_SETUP=%TEMP%\MicrosoftEdgeWebview2Setup.exe"
powershell -NoProfile -ExecutionPolicy ByPass -Command "$ProgressPreference='SilentlyContinue'; Invoke-WebRequest -UseBasicParsing -Uri 'https://go.microsoft.com/fwlink/p/?LinkId=2124703' -OutFile $env:WV2_SETUP"
if errorlevel 1 goto :webview2_fail
"%WV2_SETUP%" /silent /install
del "%WV2_SETUP%" >nul 2>nul
call :has_webview2
if errorlevel 1 goto :webview2_fail
echo [%DATE% %TIME%] [INFO] WebView2 installed. >> "%LOG_FILE%"
exit /b 0

:webview2_fail
del "%WV2_SETUP%" >nul 2>nul
echo [%DATE% %TIME%] [ERROR] Could not install WebView2. >> "%ERR_LOG_FILE%"
echo Could not install WebView2. Check the internet connection and run this again,
echo   or install the "Evergreen Bootstrapper" from https://developer.microsoft.com/microsoft-edge/webview2/
pause
exit /b 1

:has_webview2
rem Same registry keys pywebview checks (per-machine 64/32-bit, per-user). "pv" is the installed version.
for %%K in ("HKLM\SOFTWARE\WOW6432Node" "HKLM\SOFTWARE" "HKCU\Software") do (
  for /f "tokens=1,3" %%A in ('reg query "%%~K\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}" /v pv 2^>nul') do (
    if /i "%%A"=="pv" if not "%%B"=="" if not "%%B"=="0.0.0.0" exit /b 0
  )
)
exit /b 1
