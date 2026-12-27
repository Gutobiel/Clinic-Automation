@echo off
title PAINEL DE GUIAS - NOVA GESTA
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
  echo Primeira vez neste computador: instalando o sistema. Isto leva alguns minutos.
  call 0_INSTALAR_AMBIENTE.bat
  if not exist ".venv\Scripts\python.exe" (
    echo.
    echo [PROBLEMA] A instalacao nao terminou. Veja as mensagens acima.
    pause
    exit /b 1
  )
)

".venv\Scripts\python.exe" -X utf8 scripts\iniciar_painel.py
if errorlevel 1 pause
