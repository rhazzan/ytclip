@echo off
rem Start the ytclip engine (local HTTP server on 127.0.0.1:8791).
rem Works from any folder; leave this window open while you use the extension.
setlocal
title ytclip engine
cd /d "%~dp0server"

set "PY=python"
python --version >nul 2>nul
if errorlevel 1 (
  py -3 --version >nul 2>nul
  if errorlevel 1 (
    echo Python 3.10+ was not found. Install it from https://www.python.org/downloads/
    echo and reopen this window.
    pause
    exit /b 1
  )
  set "PY=py -3"
)

echo ytclip engine on http://127.0.0.1:8791  (Ctrl+C to stop)
%PY% ytclip_server.py
if errorlevel 1 (
  echo.
  echo The engine exited with an error. See the message above.
  pause
)
