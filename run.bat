@echo off
setlocal EnableExtensions
cd /d "%~dp0"

set "MODE=prod"
set "REBUILD=0"
:parse_args
if "%~1"=="" goto :args_done
if /i "%~1"=="--dev" set "MODE=dev"
if /i "%~1"=="--rebuild" set "REBUILD=1"
if /i "%~1"=="--help" goto :usage
shift
goto :parse_args
:args_done

set "ACE_HOST=127.0.0.1"
set "ACE_PORT=8766"
if exist ".env" (
  for /f "usebackq tokens=1,* delims==" %%A in (".env") do (
    if /i "%%A"=="ACE_HOST" set "ACE_HOST=%%B"
    if /i "%%A"=="ACE_PORT" set "ACE_PORT=%%B"
  )
)

echo(
echo   =============================================
echo     Katyusha Order  ^|  Local Research Terminal
echo   =============================================
echo(

set "ACE_VENV=%~dp0.venv"
set "PY=%ACE_VENV%\Scripts\python.exe"

if not exist "%PY%" (
  echo [setup] Creating local Python virtual environment ^(.venv^)...
  where uv >nul 2>&1
  if not errorlevel 1 (
    uv venv "%ACE_VENV%" || goto :err
  ) else (
    where py >nul 2>&1
    if not errorlevel 1 (
      py -3 -m venv "%ACE_VENV%" || goto :err
    ) else (
      where python >nul 2>&1 || (
        echo [error] Python 3.11+ was not found. Install Python 3.11+ or uv and retry.
        goto :err
      )
      python -m venv "%ACE_VENV%" || goto :err
    )
  )
)

echo [setup] Installing Python dependencies...
where uv >nul 2>&1
if not errorlevel 1 (
  uv pip install --python "%PY%" -r backend\requirements.txt || goto :err
) else (
  "%PY%" -m pip install --upgrade pip >nul 2>&1
  "%PY%" -m pip install -r backend\requirements.txt || goto :err
)

if not exist "data" mkdir "data"
echo [setup] Running database migrations...
"%PY%" -m alembic upgrade head || goto :err

where npm >nul 2>&1 || (
  echo [error] npm was not found. Install Node.js 18+ and retry.
  goto :err
)

if not exist "frontend\node_modules" goto :install_frontend
fc /b frontend\package.json frontend\node_modules\.ace_pkg.lock >nul 2>&1
if errorlevel 1 goto :install_frontend
goto :frontend_ready

:install_frontend
echo [setup] Installing frontend dependencies...
pushd frontend
call npm install || (popd & goto :err)
popd
copy /y frontend\package.json frontend\node_modules\.ace_pkg.lock >nul 2>&1

:frontend_ready
if /i "%MODE%"=="dev" goto :launch_dev

if "%REBUILD%"=="1" goto :build_frontend
if not exist "frontend\dist\index.html" goto :build_frontend
goto :launch_prod

:build_frontend
echo [build] Building frontend production bundle...
pushd frontend
call npm run build || (popd & goto :err)
popd

:launch_prod
echo [run] Starting server on http://%ACE_HOST%:%ACE_PORT%
start "Katyusha Backend" cmd /c ""%PY%" -m uvicorn app.main:app --app-dir backend --host %ACE_HOST% --port %ACE_PORT%"
echo [run] Waiting for health check...
powershell -NoProfile -Command "$n=0; while($n -lt 90){ try{ (Invoke-WebRequest -UseBasicParsing 'http://%ACE_HOST%:%ACE_PORT%/api/healthz' -TimeoutSec 2) | Out-Null; exit 0 }catch{ Start-Sleep -Milliseconds 800; $n++ } }; exit 1"
if errorlevel 1 (
  echo [error] Backend did not start. Inspect the "Katyusha Backend" window above.
  pause
  exit /b 1
)
echo [run] Opening http://%ACE_HOST%:%ACE_PORT%
start "" "http://%ACE_HOST%:%ACE_PORT%"
goto :eof

:launch_dev
echo [run] Starting backend ^(reload^) on http://%ACE_HOST%:%ACE_PORT%
start "Katyusha Backend" cmd /c ""%PY%" -m uvicorn app.main:app --app-dir backend --host %ACE_HOST% --port %ACE_PORT% --reload"
powershell -NoProfile -Command "$n=0; while($n -lt 90){ try{ (Invoke-WebRequest -UseBasicParsing 'http://%ACE_HOST%:%ACE_PORT%/api/healthz' -TimeoutSec 2) | Out-Null; exit 0 }catch{ Start-Sleep -Milliseconds 800; $n++ } }; exit 1"
if errorlevel 1 (
  echo [error] Backend did not start. Inspect the "Katyusha Backend" window above.
  pause
  exit /b 1
)
echo [run] Starting Vite dev server on http://localhost:5173
pushd frontend
start "Katyusha Frontend" cmd /c "npm run dev"
popd
timeout /t 4 /nobreak >nul
start "" "http://localhost:5173"
goto :eof

:usage
echo Usage: run.bat [--dev] [--rebuild]
goto :eof

:err
echo(
echo [error] Setup failed. Check Python 3.11+ and Node.js 18+.
pause
exit /b 1
