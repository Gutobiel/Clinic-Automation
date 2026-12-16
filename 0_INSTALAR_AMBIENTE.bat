@echo off
title AEGIS CLINIC AUTOMATION - INSTALACAO DO AMBIENTE
cd /d "%~dp0"

echo ============================================================================
echo   AEGIS CLINIC AUTOMATION - INSTALACAO AUTOMATICA DO AMBIENTE
echo ============================================================================
echo.

where python >nul 2>&1
if errorlevel 1 (
  echo [ERRO] Python 3.11+ nao encontrado no PATH.
  echo Instale em https://www.python.org/downloads/ marcando "Add python.exe to PATH".
  pause
  exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
  echo [1/3] Criando ambiente virtual .venv...
  python -m venv .venv
  if errorlevel 1 (
    echo [ERRO] Falha ao criar .venv.
    pause
    exit /b 1
  )
) else (
  echo [1/3] Ambiente virtual .venv ja existe.
)

echo [2/3] Instalando dependencias Python...
".venv\Scripts\python.exe" -m pip install --upgrade pip
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 (
  echo [ERRO] Falha ao instalar requirements.txt.
  pause
  exit /b 1
)

echo [3/3] Instalando navegador Chromium do Playwright...
".venv\Scripts\python.exe" -m playwright install chromium
if errorlevel 1 (
  echo [ERRO] Falha ao instalar Chromium do Playwright.
  pause
  exit /b 1
)

echo.
if not exist "tenants\nova-gesta\.env" (
  echo [ATENCAO] Copie o arquivo "tenants\nova-gesta\.env" para esta pasta antes de rodar!
  echo           (Base de exemplo em tenants\nova-gesta\.env.example)
) else (
  echo [OK] Arquivo tenants\nova-gesta\.env encontrado.
)

echo.
echo ============================================================================
echo   INSTALACAO CONCLUIDA!
echo   Proximos passos neste computador:
echo     1. Copie tenants\nova-gesta\.env (se ainda nao copiou)
echo     2. Rode scripts\renovar_google_oauth.bat (1x para conectar o Drive)
echo     3. Rode scripts\renovar_sessao_igut.bat (1x para conectar o iGUT Web)
echo     4. Execute 1_EMITIR_GUIA_REAL_DO_DRIVE.bat ou 4_AGUARDAR_AGENDAMENTO_CPF_AO_VIVO.bat
echo ============================================================================
echo.
pause
