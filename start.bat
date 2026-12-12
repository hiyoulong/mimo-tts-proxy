@echo off
rem ASCII-only on purpose: cmd.exe mangles UTF-8 Chinese inside .bat blocks.
setlocal
cd /d "%~dp0"
title MiMo TTS Proxy

set "PY=.venv\Scripts\python.exe"

if not exist "%PY%" (
  echo [1/3] Creating virtualenv .venv ...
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
  pause
  exit /b 1
)

"%PY%" -c "import fastapi, uvicorn, httpx, multipart" >nul 2>nul
if errorlevel 1 (
  echo [2/3] Installing dependencies ...
  where uv >nul 2>nul
  if not errorlevel 1 (
    uv pip install --python "%PY%" -r requirements.txt
  ) else (
    "%PY%" -m pip install -q -r requirements.txt
  )
)

rem ffmpeg is a system binary; imageio-ffmpeg ships a static copy with the pip deps.
where ffmpeg >nul 2>nul
if errorlevel 1 (
  "%PY%" -c "import imageio_ffmpeg" >nul 2>nul
  if errorlevel 1 (
    echo [warn] ffmpeg not found - only wav/pcm output will work.
    echo        Install ffmpeg, or run: "%PY%" -m pip install imageio-ffmpeg
  ) else (
    echo ffmpeg: using the bundled imageio-ffmpeg binary
  )
) else (
  echo ffmpeg: found in PATH
)

if not exist ".env" (
  copy ".env.example" ".env" >nul
  echo [3/3] Created .env - set the key with: .venv\Scripts\python mimoctl.py key set-mimo ^<KEY^>
)

rem .env may hold a Linux absolute path; use a relative dir on Windows.
if not defined MIMO_PROXY_DATA_DIR set "MIMO_PROXY_DATA_DIR=./data"

echo.
echo   MiMo TTS Proxy on http://127.0.0.1:8800  (API only - manage with mimoctl.py)
echo   Stop: Ctrl+C
echo.
"%PY%" server.py

echo.
echo Server stopped.
pause
