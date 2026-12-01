@echo off
title FLIPBOT - SETUP (one time)
cd /d "%~dp0"
echo ============================================================
echo   Creates a private Python environment in .venv and installs
echo   what the bot needs. Needs Python 3.9 or newer (3.12 best).
echo ============================================================
set "BASE="
py -3.12 -c "" >nul 2>&1 && set "BASE=py -3.12"
if not defined BASE py -3.11 -c "" >nul 2>&1 && set "BASE=py -3.11"
if not defined BASE python -c "import sys; sys.exit(sys.version_info < (3, 9))" >nul 2>&1 && set "BASE=python"
if not defined BASE (
  echo Python 3.9+ not found. Install Python 3.12 from https://www.python.org/downloads/
  echo and tick "Add Python to PATH", then run setup.bat again.
  pause
  exit /b 1
)
%BASE% -m venv .venv || (echo Could not create .venv & pause & exit /b 1)
.venv\Scripts\python.exe -m pip install -r requirements.txt || (echo pip install failed & pause & exit /b 1)
echo.
echo Done. Now use start_sim.bat, start_mt5.bat or backtest.bat.
pause
