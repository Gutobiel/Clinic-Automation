@echo off
title AEGIS - RENOVAR SESSAO IGUT (DR. MARCONDES)
cd /d "%~dp0\.."
if not exist ".venv\Scripts\python.exe" (
  echo [ERRO] Ambiente Python .venv nao encontrado em %CD%
  pause
  exit /b 1
)
echo ============================================================================
echo  Renovacao de Sessao iGUT - Medico Emissor (Dr. Marcondes)
echo  Conclua o login na janela do navegador para salvar a sessao automaticamente.
echo ============================================================================
set "PYTHONPATH=%CD%"
".venv\Scripts\python.exe" -u "scripts\calibrar_sessao_medico_igut.py"
echo.
pause
