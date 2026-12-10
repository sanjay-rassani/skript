@echo off
rem Double-click: opens the PDF Parts Extractor menu.
cd /d "%~dp0"
call :findpy || goto :nopython
%PY% start.py
if errorlevel 1 pause
exit /b

:findpy
rem Prefer the "py" launcher, then "python" (skips the Microsoft Store stub), then .venv
set "PY="
py -3 -c "import sys" >nul 2>&1 && (set "PY=py -3" & exit /b 0)
python -c "import sys" >nul 2>&1 && (set "PY=python" & exit /b 0)
if exist ".venv\Scripts\python.exe" (set "PY=.venv\Scripts\python.exe" & exit /b 0)
exit /b 1

:nopython
echo Python 3 was not found.
echo Install it from https://www.python.org/downloads/  (tick "Add python.exe to PATH"),
echo then double-click start.bat again.
pause
