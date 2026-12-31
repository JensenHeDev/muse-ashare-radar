@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
set "PY_CMD=python"
if exist ".venv\Scripts\python.exe" (
    set "PY_CMD=.venv\Scripts\python.exe"
) else (
    where python >nul 2>nul || set "PY_CMD=py -3"
)
%PY_CMD% -m intraday_radar.server --open-browser %*
if errorlevel 1 (
    pause
    exit /b 1
)
