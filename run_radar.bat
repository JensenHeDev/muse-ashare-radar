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
echo 正在启动看盘雷达 / Starting Muse A-share radar...
%PY_CMD% fetch_ashare_radar.py %*
if errorlevel 1 (
    echo.
    echo [提示] 运行出错 / Run failed. Check dependencies with pip install -r requirements.txt
    pause
    exit /b 1
)

echo.
echo 完成！分享前请移除持仓和账户信息。 / Done. Remove private data before sharing.
pause
