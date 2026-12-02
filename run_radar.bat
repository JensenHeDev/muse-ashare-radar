@echo off
chcp 65001 >nul
cd /d "%~dp0"

set PY_CMD=
if exist "F:\AiCoding\Env\Python312\python.exe" (
    set "PY_CMD=F:\AiCoding\Env\Python312\python.exe"
)
if "%PY_CMD%"=="" if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" (
    set "PY_CMD=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
)
if "%PY_CMD%"=="" (
    where python >nul 2>nul && set PY_CMD=python
)
if "%PY_CMD%"=="" (
    where py >nul 2>nul && set PY_CMD=py -3
)

if "%PY_CMD%"=="" (
    echo [错误] 未检测到 Python，请先安装 Python 3.10+ 并勾选 Add Python to PATH。
    pause
    exit /b 1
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
echo 完成！报告已保存在 output 目录下，可直接复制发送给 Muse Space。
pause
