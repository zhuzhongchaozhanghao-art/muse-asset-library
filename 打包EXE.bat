@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在打包 MUSE素材库.exe ...
python build_exe.py
if errorlevel 1 (
    echo.
    echo 打包失败，请检查上方错误信息。
    pause
    exit /b 1
)
echo.
echo 已生成最新 dist\MUSE素材库.exe，可直接发送给同事双击使用。
pause
