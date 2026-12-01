@echo off
title FLIPBOT - TEST SIMULATION (FAKE random prices)
cd /d "%~dp0"
set "PY=python"
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"
echo ============================================================
echo   TEST SIMULATION ONLY - random FAKE prices, NOT MT5.
echo   For real trading data use start_mt5.bat instead.
echo ============================================================
start "" http://127.0.0.1:8765
%PY% run.py --sim --speed 5
pause
