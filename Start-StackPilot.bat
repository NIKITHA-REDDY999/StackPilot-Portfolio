@echo off
setlocal
set "PY=%~dp0backend\.venv\Scripts\python.exe"
if not exist "%PY%" (
  echo StackPilot cannot start because backend\.venv\Scripts\python.exe is missing.
  if not "%STACKPILOT_NO_PAUSE%"=="1" pause
  exit /b 1
)
"%PY%" "%~dp0backend\launcher.py" start
set "RESULT=%ERRORLEVEL%"
if not "%RESULT%"=="0" if not "%STACKPILOT_NO_PAUSE%"=="1" pause
exit /b %RESULT%
