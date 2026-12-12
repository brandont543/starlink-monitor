@echo off
setlocal EnableExtensions
cd /d "%~dp0"

where py >nul 2>&1
if %ERRORLEVEL%==0 (
  set "PY=py -3"
) else (
  set "PY=python"
)

%PY% -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)"
if errorlevel 1 (
  echo Python 3.11 or newer is required.
  echo Install it from https://www.python.org/downloads/ and check "Add python.exe to PATH".
  pause
  exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
  echo Creating virtual environment...
  %PY% -m venv .venv
  if errorlevel 1 goto :fail
)

echo Installing dependencies...
".venv\Scripts\python.exe" -m pip install --upgrade pip
if errorlevel 1 goto :fail
".venv\Scripts\python.exe" -m pip install -r "%~dp0requirements.txt"
if errorlevel 1 goto :fail

".venv\Scripts\python.exe" -c "import app.__main__, grpc, PIL"
if errorlevel 1 goto :fail

if not exist "data" mkdir "data"
set "PYW=%~dp0.venv\Scripts\pythonw.exe"
if not exist "%PYW%" set "PYW=%~dp0.venv\Scripts\python.exe"
start "Starlink Monitor" /D "%~dp0" "%PYW%" -m app
echo.
echo Starlink Monitor is starting.
echo Leave the dashboard open, or close it to the system tray.
echo Logs are written to data\monitor.log
echo You can close this window.
timeout /t 4 /nobreak >nul
exit /b 0

:fail
echo.
echo Starlink Monitor failed to start. See the messages above.
pause
exit /b 1
