@echo off
title FLIPBOT - REAL MT5 DATA (keep this window open)
cd /d "%~dp0"
set "PY=python"
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"
echo ============================================================
echo   FLIPBOT - connecting to your MT5 (REAL prices)
echo   Keep MT5 open and logged in. Keep THIS window open.
echo   To stop the bot: press Ctrl+C or close this window.
echo ============================================================
start "" http://127.0.0.1:8765
%PY% run.py
pause
