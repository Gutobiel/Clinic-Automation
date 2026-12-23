@echo off
setlocal
title AEGIS - PREPARAR PEDIDOS MEDICOS NO iGUT
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo [ERRO] Rode primeiro o 0_INSTALAR_AMBIENTE.bat
  pause
  exit /b 1
)
".venv\Scripts\python.exe" -c "import pypdf" >nul 2>&1
if errorlevel 1 (
  echo Instalando a peca que le os PDFs. So acontece uma vez...
  ".venv\Scripts\python.exe" -m pip install -q -r requirements.txt
)
set "OPCOES=%*"
set "DIA="
if "%~1"=="" set /p DIA=Data da agenda, DD/MM/AAAA, ou ENTER para amanha: 
if defined DIA set "OPCOES=--data %DIA%"
echo Primeiro, so a lista. Nada e preenchido no iGUT.
".venv\Scripts\python.exe" "scripts\preparar_pedidos_medicos.py" %OPCOES%
if errorlevel 1 (
  echo.
  pause
  exit /b 1
)
echo.
set "RESP="
set /p RESP=Continuar no iGUT agora? O sistema preenche; o medico confere e assina. [s/N] 
if /i "%RESP%"=="s" ".venv\Scripts\python.exe" "scripts\preparar_pedidos_medicos.py" %OPCOES% --preparar
echo.
pause
