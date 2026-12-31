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
echo 正在拉取 A 股盘后四维共振数据包（大盘量能 + 连板梯队 + 龙虎榜 + 持仓前复权指标）...
%PY_CMD% fetch_ashare_radar.py %*
if errorlevel 1 (
    echo.
    echo [提示] 运行出错，若是首次运行请先执行：pip install -r requirements.txt
    pause
    exit /b 1
)

echo.
echo 完成！请在本地查看报告，分享前请移除持仓和账户信息。
pause
