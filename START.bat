@echo off
title Cleaning Duty Log
cd /d "%~dp0"

python --version >nul 2>&1
if errorlevel 1 (
  echo.
  echo  Python is not installed on this computer.
  echo  1. Download it from https://www.python.org/downloads/
  echo  2. When installing, TICK the box "Add python.exe to PATH"
  echo  3. Then double-click START.bat again.
  echo.
  pause
  exit /b
)

echo Installing / checking required packages (first time only takes a minute)...
python -m pip install --quiet --disable-pip-version-check -r requirements.txt

if not exist duty.db (
  echo Loading demo data...
  python seed.py --reset
)

echo.
echo  The Cleaning Duty Log is running.
echo  On this computer open:  http://localhost:5001
echo  On phones (same Wi-Fi): http://THIS-PC-IP:5001   (find the IP with: ipconfig)
echo  Keep this window open. Close it to stop the system.
echo.
start "" http://localhost:5001
python app.py
pause
