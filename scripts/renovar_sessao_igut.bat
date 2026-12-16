@echo off
chcp 65001 >nul
title Renovar sessao iGUT
echo.
echo =====================================================
echo   Renovar sessao do iGUT Web
echo =====================================================
echo.
cd /d "%~dp0.."
.venv\Scripts\python.exe scripts\renovar_sessao_igut.py
echo.
echo Pressione qualquer tecla para fechar...
pause >nul
