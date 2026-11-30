@echo off
cd /d "%~dp0"
rem a fresh download still has Windows' "came from the internet" mark: clear it (only then, it costs a second)
dir /r "app.py" 2>nul | find ":Zone.Identifier" >nul && powershell -NoProfile -Command "Get-ChildItem -LiteralPath '%~dp0.' -File -ErrorAction SilentlyContinue | Unblock-File -ErrorAction SilentlyContinue"
rem inside a OneDrive-synced folder? offer to move out (only checked when the path mentions OneDrive)
echo "%~dp0" | find /i "onedrive" >nul && if not exist ".onedrive-ok" (
  powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0onedrive.ps1" -AppDir "%~dp0."
  if errorlevel 3 exit /b
)
rem the folder was moved since last time: repoint the Python environment and the shortcuts
set "WAS="
if exist ".venv\location.txt" set /p WAS=<".venv\location.txt"
if exist ".venv\pyvenv.cfg" if /i not "%WAS%"=="%~dp0" powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0relocate.ps1" -AppDir "%~dp0."
if not exist ".venv\Scripts\python.exe" (
  echo First run - installing everything. This happens only once.
  call install.bat
)
".venv\Scripts\python.exe" app.py
pause
