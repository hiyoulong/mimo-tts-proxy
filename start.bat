@echo off
rem ASCII-only on purpose: cmd.exe mangles UTF-8 Chinese inside .bat blocks.
rem ONE entry point: prepares .venv + deps + .env, then opens the interactive menu.
rem Menu item 1 starts the service in this window; Ctrl+C returns to the menu.
chcp 65001 >nul
setlocal
cd /d "%~dp0"
title MiMo TTS Proxy

set "PY=.venv\Scripts\python.exe"

if not exist "%PY%" (
  echo [1/2] Creating virtualenv .venv ...
  where uv >nul 2>nul
  if not errorlevel 1 (
    uv venv .venv
  ) else (
    python -m venv .venv
  )
)

if not exist "%PY%" (
  echo.
  echo Failed to create virtualenv. Install Python 3.10+ and add it to PATH.
  echo Download: https://www.python.org/downloads/windows/
  pause
  exit /b 1
)

"%PY%" -c "import fastapi, uvicorn, httpx, multipart, imageio_ffmpeg" >nul 2>nul
if errorlevel 1 (
  echo [2/2] Installing dependencies ...
  "%PY%" -m pip install -q --disable-pip-version-check -r requirements.txt
  "%PY%" -c "import fastapi, uvicorn, httpx, multipart, imageio_ffmpeg" >nul 2>nul
  if errorlevel 1 (
    echo Default PyPI looks unreachable, retrying with the Tsinghua mirror ...
    "%PY%" -m pip install -q --disable-pip-version-check -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt
  )
)

if not exist ".env" (
  copy ".env.example" ".env" >nul
  echo Created .env - set the MiMo key from menu item 2.
)

"%PY%" mimoctl.py menu
echo.
pause
