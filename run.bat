@echo off
chcp 65001 >nul
cd /d "%~dp0"
title IPTV 直播源自动更新

rem 计划任务调用时传 auto，跑完不 pause、不弹提示
set "SILENT="
set "ARGS=%*"
if /I "%~1"=="auto" (
    set "SILENT=1"
    set "ARGS="
)

echo ============================================
echo   IPTV 直播源自动更新
echo   目录: %CD%
echo ============================================
echo.

python -c "import requests, yaml" 2>nul
if errorlevel 1 (
    echo [1/2] 首次运行，安装依赖 ...
    python -m pip install -q -r requirements.txt
    if errorlevel 1 (
        echo.
        echo [错误] 依赖安装失败，请确认已装 Python 并加入 PATH
        if not defined SILENT pause
        exit /b 1
    )
)

echo [2/2] 开始采集 ...
echo.
python collector.py %ARGS%

if errorlevel 1 (
    echo.
    echo [错误] 运行失败，请把上面的报错内容发出来
    if not defined SILENT pause
    exit /b 1
)

echo.
echo 完成。live.txt / live.m3u 已更新。
if not defined SILENT pause
