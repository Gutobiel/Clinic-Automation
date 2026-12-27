@echo off
title CRIAR ATALHO DO PAINEL
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$s = (New-Object -ComObject WScript.Shell).CreateShortcut([Environment]::GetFolderPath('Desktop') + '\Painel de guias.lnk');" ^
  "$s.TargetPath = '%~dp0INICIAR_PAINEL.bat'; $s.WorkingDirectory = '%~dp0'; $s.WindowStyle = 7;" ^
  "$s.IconLocation = '%SystemRoot%\System32\shell32.dll,21'; $s.Description = 'Abre o painel de guias da Nova Gesta'; $s.Save()"
if errorlevel 1 (
  echo [PROBLEMA] Nao consegui criar o atalho.
) else (
  echo Pronto: o atalho "Painel de guias" esta na area de trabalho.
)
pause
