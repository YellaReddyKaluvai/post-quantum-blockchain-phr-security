@echo off
setlocal
cd /d "%~dp0"
where py >nul 2>&1
if errorlevel 1 (
 echo Install Python 3.12 for Windows with the Python launcher, then reopen this file.
 pause
 exit /b 1
)
if not exist ".venv\Scripts\python.exe" py -3 -m venv .venv
if errorlevel 1 goto failed
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto failed
".venv\Scripts\python.exe" import_local.py
if errorlevel 1 goto failed
pause
exit /b 0
:failed
echo Preview or import was interrupted. Please check the message above.
pause
exit /b 1
