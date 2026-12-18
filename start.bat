@echo off
chcp 65001 >nul
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo [ERRO] Ambiente virtual .venv nao encontrado.
    echo Execute primeiro: powershell -ExecutionPolicy Bypass -File setup_windows.ps1
    pause
    exit /b 1
)

echo === AirSDRmon ===
echo Iniciando servidor em http://127.0.0.1:8000 ...
start "" /b cmd /c "timeout /t 2 /nobreak >nul & start http://127.0.0.1:8000"
".venv\Scripts\python.exe" -m uvicorn backend.main:app --host 127.0.0.1 --port 8000
pause
