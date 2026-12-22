@echo off
setlocal
cd /d "%~dp0"
if /i "%~1"=="--help" goto help
set "ACE_VENV=%~dp0.venv"
set "PY=%ACE_VENV%\Scripts\python.exe"
if not exist "%PY%" (
  echo Local Python environment missing: "%ACE_VENV%"
  echo Run run.bat once before using Osmosis Preview.
  pause
  exit /b 1
)
if not exist "data" mkdir "data"
set "tag=%RANDOM%-%RANDOM%"
"%PY%" -B "tools\osmosis_allocator.py" --out "data\osmosis-preview-%tag%"
set "rc=%ERRORLEVEL%"
if "%rc%"=="0" echo Snapshot and proposal saved in data\osmosis-preview-%tag%\
pause
exit /b %rc%
:help
echo Osmosis Preview: read-only; builds local JSON proposal and never changes BRAIN points.
