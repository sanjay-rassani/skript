@echo off
rem Double-click: creates .venv and installs the required packages.
rem Run "setup.bat --fresh" to delete .venv and rebuild it from scratch.
cd /d "%~dp0"
set "PY="
py -3 -c "import sys" >nul 2>&1 && set "PY=py -3"
if not defined PY python -c "import sys" >nul 2>&1 && set "PY=python"
if not defined PY goto :nopython
%PY% setup_env.py %* --no-pause
pause
exit /b

:nopython
echo Python 3 was not found.
echo Install it from https://www.python.org/downloads/  (tick "Add python.exe to PATH"),
echo then double-click setup.bat again.
pause
