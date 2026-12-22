@echo off
setlocal
set "PY=%~dp0backend\.venv\Scripts\python.exe"
if not exist "%PY%" (
  echo StackPilot cannot stop because its launcher Python is missing.
  if not "%STACKPILOT_NO_PAUSE%"=="1" pause
  exit /b 1
)
"%PY%" "%~dp0backend\launcher.py" stop
set "RESULT=%ERRORLEVEL%"
if not "%RESULT%"=="0" if not "%STACKPILOT_NO_PAUSE%"=="1" pause
exit /b %RESULT%
