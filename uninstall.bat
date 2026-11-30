@echo off
rem Removes Playover completely. The real work is in uninstall.ps1.
title Playover - Uninstall
set "APPDIR=%~dp0"
rem no trailing backslash: "C:\x\" would swallow the closing quote on the command line
set "APPDIR=%APPDIR:~0,-1%"
rem leave the folder, so Windows lets us delete it at the end
cd /d "%TEMP%"
powershell -NoProfile -ExecutionPolicy Bypass -File "%APPDIR%\uninstall.ps1" -AppDir "%APPDIR%"
exit /b
