@echo off
title Agent Babysitter - Uninstall
cd /d "%~dp0"
echo.
python babysitter.py uninstall-hooks
echo.
echo  Agent Babysitter is disconnected from Claude Code.
echo  Your settings and log are still in %USERPROFILE%\.agent-babysitter (delete that folder to remove them).
echo.
pause
