@echo off
setlocal EnableExtensions
title NOVA GESTA - INSTALACAO DO SISTEMA
cd /d "%~dp0"

rem INICIAR_PAINEL.bat chama com /painel: sem pausa no fim (ele mesmo avisa se der errado).
set "DO_PAINEL="
if /i "%~1"=="/painel" set "DO_PAINEL=1"

echo ============================================================================
echo   NOVA GESTA - INSTALACAO DO SISTEMA
echo   Na primeira vez leva alguns minutos e precisa de internet.
echo ============================================================================
echo.

rem O ambiente do sistema (.venv) ja existe e funciona? Entao so confere os programas.
set "VENV_OK="
if exist ".venv\Scripts\python.exe" ".venv\Scripts\python.exe" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>&1 && set "VENV_OK=1"
if defined VENV_OK (
  echo [1/3] O ambiente do sistema ja existe.
  goto :programas
)

call :achar_python
if not defined PY_EXE call :instalar_python
if not defined PY_EXE goto :sem_python
if exist ".venv" rmdir /s /q ".venv"
echo [1/3] Criando o ambiente do sistema na pasta .venv ...
"%PY_EXE%" %PY_ARG% -m venv .venv
if errorlevel 1 goto :erro_venv

:programas
echo [2/3] Instalando os programas do sistema ...
".venv\Scripts\python.exe" -m pip install --upgrade pip --disable-pip-version-check -q
".venv\Scripts\python.exe" -m pip install -r requirements.txt --disable-pip-version-check
if errorlevel 1 goto :erro_pip

echo [3/3] Instalando o navegador da automacao ...
".venv\Scripts\python.exe" -m playwright install chromium
if errorlevel 1 goto :erro_navegador

rem Guarda a lista instalada: o INICIAR_PAINEL.bat instala de novo quando ela muda.
copy /y "requirements.txt" ".venv\requisitos-instalados.txt" >nul
echo.
echo [OK] Instalacao concluida.
if defined DO_PAINEL exit /b 0
echo.
echo Agora de dois cliques em INICIAR_PAINEL.bat para abrir o painel.
echo Na primeira vez ele pergunta os acessos da clinica.
echo.
pause
exit /b 0

rem ---------------------------------------------------------------------------
:achar_python
rem Procura o Python 3.11 ou mais novo: primeiro o lancador "py", que vem no
rem instalador do python.org mesmo sem marcar o PATH; depois "python" e as pastas de costume.
set "PY_EXE="
set "PY_ARG="
for %%V in (3.12 3.13 3.11) do if not defined PY_EXE call :testar_python py -%%V
if not defined PY_EXE call :testar_python py -3
if not defined PY_EXE call :testar_python python
for %%V in (312 313 311) do (
  if not defined PY_EXE call :testar_python "%LOCALAPPDATA%\Programs\Python\Python%%V\python.exe"
  if not defined PY_EXE call :testar_python "%ProgramFiles%\Python%%V\python.exe"
)
exit /b 0

:testar_python
rem O atalho "python" da Microsoft Store, sem Python de verdade, falha aqui e fica de fora.
"%~1" %~2 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>&1
if errorlevel 1 exit /b 0
set "PY_EXE=%~1"
set "PY_ARG=%~2"
exit /b 0

:instalar_python
echo.
echo [ATENCAO] Nao achei o Python 3.11 ou mais novo neste computador.
where winget >nul 2>&1
if errorlevel 1 exit /b 0
set "RESPOSTA="
set /p "RESPOSTA=Posso instalar o Python 3.12 agora? Digite S e aperte ENTER: "
if /i not "%RESPOSTA%"=="S" exit /b 0
echo Instalando o Python 3.12. Se o Windows perguntar, clique em Sim.
winget install --id Python.Python.3.12 -e --source winget --scope user --silent --accept-package-agreements --accept-source-agreements
call :achar_python
if defined PY_EXE exit /b 0
winget install --id Python.Python.3.12 -e --source winget --silent --accept-package-agreements --accept-source-agreements
call :achar_python
exit /b 0

:sem_python
echo.
echo [PROBLEMA] Preciso do Python 3.11 ou mais novo. Recomendo o 3.12.
echo   1. Abra https://www.python.org/downloads/windows/
echo   2. Baixe o "Windows installer (64-bit)" do Python 3.12
echo   3. Na primeira tela da instalacao, marque "Add python.exe to PATH"
echo   4. Depois, de dois cliques de novo em INICIAR_PAINEL.bat
goto :falhou

:erro_venv
echo [PROBLEMA] Nao consegui criar o ambiente do sistema na pasta .venv.
goto :falhou

:erro_pip
echo [PROBLEMA] Nao consegui instalar os programas. Confira a internet e tente de novo.
goto :falhou

:erro_navegador
echo [PROBLEMA] Nao consegui instalar o navegador da automacao. Confira a internet e tente de novo.
goto :falhou

:falhou
if not defined DO_PAINEL pause
exit /b 1
