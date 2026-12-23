@echo off
rem Installer for Persian speakers. The text is in the window it opens, because
rem this black window can't show Persian properly.
setlocal
title Agent Babysitter - Install (Farsi)
cd /d "%~dp0"

python --version >nul 2>&1
if errorlevel 1 (
    echo.
    echo  Python is not installed. Opening the Persian guide in your browser...
    echo  Install Python, tick "Add python.exe to PATH", then run this file again.
    echo.
    start "" "https://github.com/RoyaVosoughi/agent-babysitter/blob/main/README.fa.md#python"
    pause
    exit /b 1
)

echo.
echo  Please continue in the Persian window. Keep this one open until you finish.
python babysitter.py setup --language fa
if errorlevel 1 (
    echo.
    echo  Something went wrong. The message above says why.
    pause
    exit /b 1
)
