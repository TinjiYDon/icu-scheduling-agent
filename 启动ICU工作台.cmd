@echo off
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONDONTWRITEBYTECODE=1"
set "ICU_PY=%ICU_V1_PYTHON%"
if not defined ICU_PY if exist ".venv\Scripts\python.exe" set "ICU_PY=.venv\Scripts\python.exe"
if not defined ICU_PY set "ICU_PY=python"
"%ICU_PY%" -B scripts\start_v1.py %*
if errorlevel 1 (
  echo See docs\V1_CONSOLE.md for setup and troubleshooting.
  pause
  exit /b 1
)
endlocal
