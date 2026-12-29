@echo off
setlocal EnableExtensions
title ACESSOS DA CLINICA - NOVA GESTA
cd /d "%~dp0"

rem Cria ou troca os acessos da clinica (tenants\nova-gesta\.env). ENTER mantem o que ja esta.
if exist ".venv\Scripts\python.exe" goto :configurar
call 0_INSTALAR_AMBIENTE.bat /painel
if errorlevel 1 goto :falhou

:configurar
".venv\Scripts\python.exe" -X utf8 scripts\configurar_clinica.py
pause
exit /b 0

:falhou
echo.
echo [PROBLEMA] A instalacao nao terminou. Veja as mensagens acima.
pause
exit /b 1
