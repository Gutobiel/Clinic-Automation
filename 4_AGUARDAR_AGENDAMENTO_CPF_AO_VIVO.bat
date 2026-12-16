@echo off
title AEGIS - AGUARDAR NOVO AGENDAMENTO NO iGUT (POR CPF) E EMITIR GUIA AUTOMATICAMENTE
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo [ERRO] Ambiente Python .venv nao encontrado em %CD%
  pause
  exit /b 1
)
".venv\Scripts\python.exe" "scripts\watcher_agendamento_cpf.py" %*
echo.
pause
