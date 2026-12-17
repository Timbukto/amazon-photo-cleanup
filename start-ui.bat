@echo off
rem Launch the localhost review UI. Picks a real Python (not the Store stub).
setlocal
if exist "%LOCALAPPDATA%\Programs\Python\Python313\python.exe" set "PY=%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
if not defined PY py -3.13 --version >nul 2>&1 && set "PY=py -3.13"
if not defined PY python --version >nul 2>&1 && set "PY=python"
if not defined PY (
  echo Python 3.13 not found. Install from https://www.python.org/downloads/ then re-run.
  pause
  exit /b 1
)
cd /d "%~dp0"
%PY% -m pip install -q -r requirements.txt
%PY% -m app.cli serve --port 8765
pause
