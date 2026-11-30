@echo off
setlocal
cd /d "%~dp0"
title Playover - Setup
echo.
echo ===== Playover setup =====
echo This downloads Python, PyTorch, Demucs and the other libraries (about 3 GB with GPU support).
echo Everything goes into this folder. The only thing created outside it is a Start menu
echo shortcut (and a Desktop one, if you want). To remove it all later, run uninstall.bat.
echo.

rem Keep uv, its download cache and Python itself inside this folder (nothing in the user profile).
set "APPDIR=%~dp0"

rem Don't install gigabytes into a OneDrive-synced folder (Desktop and Documents often are).
echo "%APPDIR%" | find /i "onedrive" >nul && if not exist ".onedrive-ok" (
  powershell -NoProfile -ExecutionPolicy Bypass -File "%APPDIR%onedrive.ps1" -AppDir "%APPDIR%."
  if errorlevel 3 exit /b
)

rem Files extracted from a downloaded ZIP carry Windows' "came from the internet" mark, which makes
rem Windows ask before every run of a .bat file. Clear it from the scripts (the top-level files are the only ones Windows runs).
powershell -NoProfile -Command "Get-ChildItem -LiteralPath '%APPDIR%.' -File -ErrorAction SilentlyContinue | Unblock-File -ErrorAction SilentlyContinue"
set "UV_CACHE_DIR=%APPDIR%.cache\uv"
set "UV_PYTHON_INSTALL_DIR=%APPDIR%.python"
set "UV_NO_CONFIG=1"
set "UV=%APPDIR%.tools\uv.exe"

if exist "%UV%" goto have_uv
echo [1/5] Downloading uv (Python package manager) into this folder...
rem Straight from uv's GitHub releases. (Not the "download a script and run it" installer: that pattern
rem is what a lot of malware does, so antivirus programs tend to block it.)
powershell -NoProfile -Command "$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue'; [Net.ServicePointManager]::SecurityProtocol='Tls12'; $a = if ($env:PROCESSOR_ARCHITECTURE -eq 'ARM64') {'aarch64'} else {'x86_64'}; $z = Join-Path $env:TEMP 'playover-uv.zip'; Invoke-WebRequest -UseBasicParsing ('https://github.com/astral-sh/uv/releases/latest/download/uv-' + $a + '-pc-windows-msvc.zip') -OutFile $z; Expand-Archive -Force $z '%APPDIR%.tools'; Remove-Item $z; $u = Get-ChildItem '%APPDIR%.tools' -Recurse -Filter uv.exe | Select-Object -First 1; if ($u -and $u.DirectoryName -ne (Resolve-Path '%APPDIR%.tools').Path) { Get-ChildItem $u.DirectoryName -File | Move-Item -Destination '%APPDIR%.tools' -Force }"
if not exist "%UV%" (
  echo      Direct download failed - trying uv's own installer.
  powershell -NoProfile -ExecutionPolicy ByPass -c "$env:UV_UNMANAGED_INSTALL='%APPDIR%.tools'; irm https://astral.sh/uv/install.ps1 | iex"
)
if not exist "%UV%" (
  echo.
  echo ERROR: could not download uv. Check your internet connection and try again.
  pause & exit /b 1
)
:have_uv

rem If the folder was moved, repoint the existing environment instead of rebuilding it.
if exist ".venv\pyvenv.cfg" powershell -NoProfile -ExecutionPolicy Bypass -File "%APPDIR%relocate.ps1" -AppDir "%APPDIR%."
rem An environment made by an older version may point at a Python outside this folder: rebuild it once.
if exist ".venv\pyvenv.cfg" (
  powershell -NoProfile -c "if ((Get-Content '.venv\pyvenv.cfg' -Raw) -like ('*' + '%APPDIR%.python' + '*')) { exit 0 } else { exit 1 }"
  if errorlevel 1 (
    echo      The existing environment uses a Python outside this folder - rebuilding it here.
    rmdir /s /q ".venv"
  )
)

echo [2/5] Creating a private Python 3.11 environment in .venv ...
if not exist ".venv\Scripts\python.exe" (
  "%UV%" venv .venv --python 3.11 --python-preference only-managed
  if errorlevel 1 ( echo ERROR creating the environment. & pause & exit /b 1 )
)
set "PY=.venv\Scripts\python.exe"

echo [3/5] Installing PyTorch...
where nvidia-smi >nul 2>&1
if %errorlevel%==0 (
  echo      NVIDIA GPU found - installing the GPU version.
  "%UV%" pip install --python "%PY%" torch==2.5.1 torchaudio==2.5.1 --index-url https://download.pytorch.org/whl/cu121
) else (
  echo      No NVIDIA GPU found - installing the CPU version. Separation will be slower.
  "%UV%" pip install --python "%PY%" torch==2.5.1 torchaudio==2.5.1 --index-url https://download.pytorch.org/whl/cpu
)
if errorlevel 1 ( echo ERROR installing PyTorch. & pause & exit /b 1 )

echo [4/5] Installing Demucs and the app libraries...
"%UV%" pip install --python "%PY%" -r requirements.txt
rem keep the YouTube downloader current: YouTube changes often
"%UV%" pip install --python "%PY%" -U "yt-dlp[default,deno]"
if errorlevel 1 ( echo ERROR installing libraries. & pause & exit /b 1 )

echo [5/5] Installing the RoFormer engine (audio-separator)...
"%UV%" pip install --python "%PY%" "audio-separator[cpu]"
if errorlevel 1 (
  echo WARNING: the RoFormer engine could not be installed. Demucs still works.
  echo          Run install.bat again later to retry.
)

rem the download cache is only needed during setup
"%UV%" cache clean >nul 2>&1

echo Creating shortcuts...
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0create_shortcut.ps1" -Where Ask
rem remember where the folder is (see relocate.ps1)
powershell -NoProfile -ExecutionPolicy Bypass -File "%APPDIR%relocate.ps1" -AppDir "%APPDIR%." >nul

echo.
echo ===== Done! Open "Playover" from the Start menu (or the Desktop, if you added it) =====
echo.
pause
