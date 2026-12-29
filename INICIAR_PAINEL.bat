@echo off
setlocal EnableExtensions
title PAINEL DE GUIAS - NOVA GESTA
cd /d "%~dp0"

rem Instala na primeira vez, e de novo quando a lista de programas (requirements.txt) muda.
set "INSTALAR="
if not exist ".venv\Scripts\python.exe" set "INSTALAR=1"
if not exist ".venv\requisitos-instalados.txt" set "INSTALAR=1"
if not defined INSTALAR fc /b "requirements.txt" ".venv\requisitos-instalados.txt" >nul 2>&1 || set "INSTALAR=1"
if not defined INSTALAR goto :abrir
call 0_INSTALAR_AMBIENTE.bat /painel
if errorlevel 1 goto :falhou

:abrir
rem Na primeira vez, o programa pergunta os acessos da clinica (ou pede o arquivo .env).
".venv\Scripts\python.exe" -X utf8 scripts\iniciar_painel.py
if errorlevel 1 pause
exit /b 0

:falhou
echo.
echo [PROBLEMA] A instalacao nao terminou. Veja as mensagens acima.
pause
exit /b 1
