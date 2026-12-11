@echo off
chcp 65001 >nul
cd /d "%~dp0"
python -c "import json,sys,urllib.request; o=urllib.request.build_opener(urllib.request.ProxyHandler({})); d=json.loads(o.open('http://127.0.0.1:8765/health',timeout=1).read().decode('utf-8')); sys.exit(0 if d.get('ok') and d.get('service')=='muse-thumb' and d.get('version')==2 else 1)" >nul 2>&1
if %errorlevel%==0 (
    echo MUSE 素材服务已在运行，直接打开浏览器...
    start "" "http://127.0.0.1:8765/"
    exit /b 0
)
start "MUSE Asset Server" cmd /k python serve.py
timeout /t 2 /nobreak >nul
start "" "http://127.0.0.1:8765/"
