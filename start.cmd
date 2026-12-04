@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    py -3 -m venv .venv || goto failed
)
if not exist ".venv\setup.ok" (
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt || goto failed
    type nul > ".venv\setup.ok"
)
".venv\Scripts\python.exe" -m playwright install chromium || goto failed
".venv\Scripts\python.exe" panel.py --open || goto failed
exit /b 0
:failed
echo Startup failed. See the details above.
pause
exit /b 1
