@echo off
setlocal
cd /d "%~dp0"

where py >nul 2>nul
if %errorlevel%==0 (set PY=py -3) else (set PY=python)

if not exist .venv (
    echo First run: installing the environment...
    %PY% -m venv .venv || (echo Python not found. Install Python 3.11+ from python.org & pause & exit /b 1)
    .venv\Scripts\python -m pip install --quiet --upgrade pip
    .venv\Scripts\python -m pip install --quiet -r requirements.txt || (echo Installation failed & pause & exit /b 1)
)

echo ARAM Coach is running. Close this window to stop it.
.venv\Scripts\python -m aram_coach
pause
