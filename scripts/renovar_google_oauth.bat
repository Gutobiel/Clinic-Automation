@echo off
chcp 65001 >nul
title Renovar Google OAuth2 - Nova Gesta
echo.
echo =====================================================
echo   Renovar autorizacao Google Drive - Nova Gesta
echo =====================================================
echo.
cd /d "%~dp0.."
.venv\Scripts\python.exe scripts\renovar_google_oauth.py
echo.
pause
