@echo off
rem Opens the Guard with fake data. No account or key needed.
cd /d "%~dp0"
where python >nul 2>nul || (echo Python is not installed. Get it from https://www.python.org/downloads/ and tick "Add to PATH". & pause & exit /b)
python demo.py
pause
