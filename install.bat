@echo off
setlocal
title Agent Babysitter - Install
cd /d "%~dp0"
echo.
echo  ==== Agent Babysitter - install ====
echo.

python --version >nul 2>&1
if errorlevel 1 (
    echo  Python is not installed.
    echo  Install it from https://www.python.org/downloads/  ^(tick "Add python.exe to PATH"^)
    echo  then run this installer again.
    echo.
    pause
    exit /b 1
)

echo  [1/4] Installing the tray icon libraries...
python -m pip install --user --quiet --disable-pip-version-check pystray pillow
if errorlevel 1 echo        Could not install them. Everything else still works, just without a tray icon.

echo  [2/4] Connecting to Claude Code...
python babysitter.py install-hooks
if errorlevel 1 goto :failed
python babysitter.py desktop-icon on

echo.
echo  [3/4] Phone alerts ^(optional^)
echo        They go through the public ntfy.sh service and include your project folder name
echo        and short step descriptions.
choice /m "       Turn on phone alerts"
if errorlevel 2 goto :check
python babysitter.py setup-phone
echo.
echo  Subscribe to the topic above in the ntfy app, then press any key to send a test alert.
pause >nul
python babysitter.py test-notify

:check
echo.
echo  [4/4] Checking everything...
echo.
python babysitter.py check
echo.
echo  Done. Open a NEW Claude Code session so it picks up the change.
echo  To see the status and settings, double-click "Agent Babysitter" on your desktop.
echo.
pause
exit /b 0

:failed
echo.
echo  Something went wrong. Nothing else was changed.
pause
exit /b 1
