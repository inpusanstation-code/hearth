@echo off
setlocal
cd /d "%~dp0"
title Hearth

rem Keep this file ASCII-only with CRLF line endings. Korean text or LF endings make cmd misread the lines.
rem This file only makes sure "uv" exists. Everything else (packages, search model, WebView2, launching)
rem is done by hearth_setup.py, which shows Korean step messages and progress bars in this window.

if not exist "%~dp0logs" mkdir "%~dp0logs"

where uv >nul 2>nul
if errorlevel 1 call :install_uv
if errorlevel 1 exit /b 1

rem uv downloads Python 3.11 here if this PC has none (its progress bar is shown), then runs the setup script.
uv run --no-project --python 3.11 "%~dp0hearth_setup.py" %*
if errorlevel 1 (
  echo.
  echo Setup did not finish. See logs\install.log for details.
  pause
  exit /b 1
)
rem The app is running now. If this console window was opened just for run.bat (double-click, or the in-app
rem restart, which older versions opened as "cmd /K"), close it. If run.bat was typed in an open console, keep that console.
setlocal EnableDelayedExpansion
echo !cmdcmdline! | find /i "run.bat" >nul
if not errorlevel 1 exit 0
endlocal
exit /b 0

:install_uv
echo ============================================================
echo  Hearth - first run on this PC
echo  Installing "uv" (the tool that installs everything else).
echo  This needs internet and takes about a minute.
echo ============================================================
powershell -NoProfile -ExecutionPolicy ByPass -Command "irm https://astral.sh/uv/install.ps1 | iex"
rem The installer updates PATH for new windows only, so add its folders to this window
set "PATH=%USERPROFILE%\.local\bin;%USERPROFILE%\.cargo\bin;%PATH%"
where uv >nul 2>nul
if errorlevel 1 (
  echo.
  echo Could not install uv. Check the internet connection, or run this in PowerShell and try again:
  echo   powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
  pause
  exit /b 1
)
echo uv installed.
exit /b 0
