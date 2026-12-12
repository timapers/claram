@echo off
setlocal

rem League runs as administrator. Windows only lets a program see your keys and clicks while
rem League has focus if that program runs as administrator too. So: ask for it once here.
net session >nul 2>&1
if %errorlevel%==0 goto elevated
echo Asking for administrator rights, so the hotkeys also work while League has focus...
powershell -NoProfile -Command "try { Start-Process -FilePath '%~f0' -Verb RunAs -ErrorAction Stop; exit 0 } catch { exit 1 }"
if %errorlevel%==0 exit /b
echo No administrator rights: the hotkeys will only work while League does not have focus.
:elevated
cd /d "%~dp0"

where py >nul 2>nul
if %errorlevel%==0 (set PY=py -3) else (set PY=python)

if not exist .venv (
    echo First run: installing the environment...
    %PY% -m venv .venv || (echo Python not found. Install Python 3.11+ from python.org & pause & exit /b 1)
    .venv\Scripts\python -m pip install --quiet --upgrade pip
    .venv\Scripts\python -m pip install --quiet -r requirements.txt || (echo Installation failed & pause & exit /b 1)
)

echo CLARAM is running. Close this window to stop it.
.venv\Scripts\python -m aram_coach
pause
