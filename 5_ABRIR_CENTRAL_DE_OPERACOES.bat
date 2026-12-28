@echo off
title AEGIS - CENTRAL DE OPERACOES (CLINICA NOVA GESTA)
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo [ERRO] Ambiente Python .venv nao encontrado em %CD%
  pause
  exit /b 1
)
echo ============================================================================
echo  AEGIS Clinic Automation — Central de Operacoes (Clinica Nova Gesta)
echo  Abrindo painel em http://127.0.0.1:8000/dashboard
echo ============================================================================
start "" "http://127.0.0.1:8000/dashboard"
".venv\Scripts\uvicorn.exe" core.api.app:app --reload --host 127.0.0.1 --port 8000
echo.
pause
