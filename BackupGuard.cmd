@echo off
rem Starts BackupGuard on this computer and opens it in the browser. Double-click it.
setlocal
cd /d "%~dp0"
set "PY=%~dp0.venv\Scripts\python.exe"
if exist "%PY%" goto check
set "PY=python"
where python >nul 2>nul
if errorlevel 1 (
  echo Python 3.11 or newer was not found. Install it from python.org and tick "Add python.exe to PATH".
  goto failed
)
:check
"%PY%" -c "import sys, fastapi, uvicorn, jinja2, boto3, fastcdc, filelock, psutil, dateutil; sys.exit(sys.version_info < (3, 11))" >nul 2>nul
if not errorlevel 1 goto start
echo Some Python packages are missing. They can be installed into a .venv folder here.
echo This needs the internet once.
choice /c YN /m "Install them now"
if errorlevel 2 goto failed
if not exist .venv\Scripts\python.exe python -m venv .venv
if errorlevel 1 goto failed
set "PY=%~dp0.venv\Scripts\python.exe"
"%PY%" -m pip install -r requirements.txt
if errorlevel 1 goto failed
goto check
:start
"%PY%" -m backupguard.lab
if errorlevel 1 goto failed
exit /b 0
:failed
echo.
echo BackupGuard did not start.
pause
exit /b 1
