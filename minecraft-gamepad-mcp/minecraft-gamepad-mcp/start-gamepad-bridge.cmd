@echo off
title Minecraft Gamepad Bridge
echo Starting Minecraft Gamepad Bridge...
echo.

REM Try the user's Python first, then fall back to the Codex runtime Python
where python >nul 2>&1
if %ERRORLEVEL%==0 (
    python "%~dp0gamepad_bridge.py"
) else (
    echo System Python not found, trying Codex runtime Python...
    "C:\Users\rueho\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe" "%~dp0gamepad_bridge.py"
)
echo.
echo Bridge stopped.
pause
