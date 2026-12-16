@echo off
chcp 65001 >nul
title Calibracao iGUT
echo.
echo =====================================================
echo   Calibracao iGUT - Nova Gesta
echo =====================================================
echo.
cd /d "%~dp0.."
.venv\Scripts\python.exe scripts\calibrar_igut.py
echo.
echo Pressione qualquer tecla para fechar...
pause >nul
