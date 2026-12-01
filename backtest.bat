@echo off
title FLIPBOT - BACKTEST on real MT5 history (no trading)
cd /d "%~dp0"
set "PY=python"
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"
echo ============================================================
echo   BACKTEST - replays real past prices from your MT5.
echo   Nothing is traded. MT5 must be open and logged in.
echo   The report opens in your browser when it is done.
echo ============================================================
%PY% backtest.py
pause
