@echo off
chcp 65001 >nul
title Delphi · 应愿而生
cd /d "%~dp0"

set "PORT=8000"
set "URL=http://127.0.0.1:%PORT%"

echo ============================================================
echo   Delphi · 应愿而生  一键启动
echo ============================================================
echo.

:: 检测是否已经在运行（若已运行则直接打开浏览器，避免端口冲突）
powershell -NoProfile -Command "try { $r = Invoke-WebRequest -UseBasicParsing -Uri '%URL%/api/health' -TimeoutSec 1; if ($r.StatusCode -eq 200) { exit 0 } else { exit 1 } } catch { exit 1 }" >nul 2>&1
if %errorlevel%==0 (
    echo [提示] 检测到 Delphi 服务已在运行，正在为你直接打开页面...
    start "" "%URL%"
    timeout /t 2 /nobreak >nul
    exit /b 0
)

:: 优先使用项目内置虚拟环境 .venv
set "PY_EXE=%~dp0.venv\Scripts\python.exe"
if not exist "%PY_EXE%" (
    where python >nul 2>&1
    if errorlevel 1 (
        echo [错误] 未找到 .venv 虚拟环境，也未在系统中检测到 Python。
        echo 请先安装 Python 3.10+ 或运行: python -m venv .venv ^&^& .venv\Scripts\pip install -r requirements.txt
        echo.
        pause
        exit /b 1
    )
    set "PY_EXE=python"
)

echo [启动] 正在启动 Delphi 后端服务 (%URL%) ...
echo [提示] 保持此窗口开启即可使用；关闭窗口或按 Ctrl+C 停止服务。
echo.

:: 后台等待服务就绪后自动弹出默认浏览器
start "" /b powershell -NoProfile -WindowStyle Hidden -Command "for ($i=0; $i -lt 30; $i++) { Start-Sleep -Milliseconds 500; try { $r = Invoke-WebRequest -UseBasicParsing -Uri '%URL%/api/health' -TimeoutSec 1; if ($r.StatusCode -eq 200) { Start-Process '%URL%'; break } } catch {} }"

"%PY_EXE%" "%~dp0run.py"
set "EXIT_CODE=%errorlevel%"
if not "%EXIT_CODE%"=="0" (
    echo.
    echo [异常退出] 服务已停止（退出码: %EXIT_CODE%），请查看上方报错信息。
    pause
)
