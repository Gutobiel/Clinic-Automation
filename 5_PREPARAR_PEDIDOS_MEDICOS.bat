@echo off
title AEGIS - PREPARAR PEDIDOS MEDICOS NO iGUT
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo [ERRO] Rode primeiro o 0_INSTALAR_AMBIENTE.bat
  pause
  exit /b 1
)
echo Primeiro, so a lista (nada e preenchido no iGUT):
".venv\Scripts\python.exe" "scripts\preparar_pedidos_medicos.py" %*
echo.
set /p RESP=Preencher estes pedidos no iGUT agora? O medico confere e assina. [s/N] 
if /i "%RESP%"=="s" ".venv\Scripts\python.exe" "scripts\preparar_pedidos_medicos.py" %* --preparar
echo.
pause
