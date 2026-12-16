@echo off
title AEGIS - DEMO INTERATIVA (CONVENIO + DATA + ESPECIALIDADE + PORTAL REAL)
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo [ERRO] Ambiente Python .venv nao encontrado em %CD%
  pause
  exit /b 1
)
".venv\Scripts\python.exe" "scripts\demo_interativa_convenio.py" %*
echo.
pause
