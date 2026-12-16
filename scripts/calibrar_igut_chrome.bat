@echo off
chcp 65001 >nul
title Calibracao iGUT - Chrome do Sistema
echo.
echo =====================================================
echo   Calibracao iGUT - Chrome/Edge do sistema
echo =====================================================
echo.
cd /d "%~dp0.."
.venv\Scripts\python.exe scripts\calibrar_igut_chrome_sistema.py
echo.
echo Pressione qualquer tecla para fechar...
pause >nul
