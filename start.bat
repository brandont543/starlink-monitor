@echo off
setlocal EnableExtensions EnableDelayedExpansion
cd /d "%~dp0"
for %%I in ("%~dp0.") do set "APPDIR=%%~fI"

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

if not exist "%APPDIR%\.venv\Scripts\python.exe" (
  echo Creating virtual environment...
  %PY% -m venv "%APPDIR%\.venv"
  if errorlevel 1 goto :fail
)

echo Installing dependencies...
"%APPDIR%\.venv\Scripts\python.exe" -m pip install --upgrade pip
if errorlevel 1 goto :fail
"%APPDIR%\.venv\Scripts\python.exe" -m pip install -r "%APPDIR%\requirements.txt"
if errorlevel 1 goto :fail

"%APPDIR%\.venv\Scripts\python.exe" -c "import app.__main__, grpc, PIL"
if errorlevel 1 goto :fail

if not exist "%APPDIR%\data" mkdir "%APPDIR%\data"
if exist "%APPDIR%\data\dashboard.url" del "%APPDIR%\data\dashboard.url"

set "PYW=%APPDIR%\.venv\Scripts\pythonw.exe"
if not exist "%PYW%" set "PYW=%APPDIR%\.venv\Scripts\python.exe"

echo Starting the dashboard...
start "" /D "%APPDIR%" "%PYW%" -m app

set "TRIES=0"
:waitloop
set /a TRIES+=1
timeout /t 1 /nobreak >nul
if exist "%APPDIR%\data\dashboard.url" (
  set /p DASHURL=<"%APPDIR%\data\dashboard.url"
  curl.exe -fsS -o NUL "!DASHURL!api/health" >nul 2>&1
  if not errorlevel 1 goto :ready
)
if !TRIES! LSS 30 goto :waitloop
goto :fail

:ready
echo.
echo The dashboard is open. You can close this window.
echo Starlink Monitor keeps running in the system tray.
timeout /t 4 /nobreak >nul
exit /b 0

:fail
echo.
echo The dashboard did not open.
if exist "%APPDIR%\data\monitor.log" (
  echo ----- data\monitor.log -----
  powershell -NoProfile -Command "Get-Content -LiteralPath '%APPDIR%\data\monitor.log' -Tail 40"
)
echo.
pause
exit /b 1
