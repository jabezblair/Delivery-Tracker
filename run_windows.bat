@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo Creating the project environment...
    py -3 -m venv .venv
    if errorlevel 1 goto failed
    echo Installing project requirements...
    .venv\Scripts\python.exe -m pip install -r requirements.txt
    if errorlevel 1 goto failed
)

echo Starting Muthoot Delivery Tracker at http://127.0.0.1:5000
.venv\Scripts\python.exe app.py
goto finished

:failed
echo Setup failed. Confirm Python 3.11 or newer and internet access, then try again.
:finished
pause
endlocal
