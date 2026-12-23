@echo off
chcp 65001 >nul
setlocal enabledelayedexpansion
cd /d "%~dp0"

set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
if "%LECTURE_WEB_PORT%"=="" set "LECTURE_WEB_PORT=18765"
set "URL=http://127.0.0.1:%LECTURE_WEB_PORT%"

rem Check if workbench server is already running
curl.exe --noproxy * -fsS --max-time 2 "%URL%/api/ping" >nul 2>&1
if %errorlevel%==0 (
    echo 课程笔记可视化工作台已在运行，正在打开 %URL%
    start "" "%URL%"
    exit /b 0
)

rem Select Python runtime (.venv first, then system python)
set "PY_BIN="
if exist "%CD%\.venv\Scripts\python.exe" (
    set "PY_BIN=%CD%\.venv\Scripts\python.exe"
) else (
    for /f "delims=" %%I in ('where python 2^>nul') do (
        if not defined PY_BIN set "PY_BIN=%%I"
    )
)

if not defined PY_BIN (
    echo [错误] 未找到 Python 3.12+。请先安装 Python 并运行 scripts\setup_windows_rtx.ps1
    pause
    exit /b 1
)

echo 正在启动 Lecture-to-Notes 可视化工作台...
echo 使用 Python: %PY_BIN%
start "Lecture-to-Notes Studio" /B "%PY_BIN%" "%CD%\web\server.py" --host 127.0.0.1 --port %LECTURE_WEB_PORT% >> "%CD%\web_server.log" 2>&1

for /L %%i in (1,1,20) do (
    curl.exe --noproxy * -fsS --max-time 1 "%URL%/api/ping" >nul 2>&1
    if !errorlevel!==0 goto :opened
    timeout /t 1 /nobreak >nul
)

:opened
start "" "%URL%"
echo 工作台已启动：%URL%
echo 日志文件：%CD%\web_server.log
endlocal
