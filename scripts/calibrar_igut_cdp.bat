@echo off
chcp 65001 >nul
title Calibracao iGUT - CDP
echo.
echo =====================================================
echo   Calibracao iGUT - Chrome real via CDP
echo =====================================================
echo.
cd /d "%~dp0.."
.venv\Scripts\python.exe scripts\calibrar_igut_cdp.py
echo.
echo Pressione qualquer tecla para fechar...
pause >nul
