@echo off
setlocal
cd /d "%~dp0"

where py >nul 2>nul
if %errorlevel%==0 (set PY=py -3) else (set PY=python)

if not exist .venv (
    echo Eerste keer: omgeving installeren...
    %PY% -m venv .venv || (echo Python niet gevonden. Installeer Python 3.11+ van python.org & pause & exit /b 1)
    .venv\Scripts\python -m pip install --quiet --upgrade pip
    .venv\Scripts\python -m pip install --quiet -r requirements.txt || (echo Installatie mislukt & pause & exit /b 1)
)

echo ARAM Coach draait. Sluit dit venster om te stoppen.
.venv\Scripts\python -m aram_coach
pause
