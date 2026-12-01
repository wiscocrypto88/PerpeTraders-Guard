@echo off
rem Double-click to start the Perpetraders Guard. Leave this window open while you trade.
cd /d "%~dp0"
where python >nul 2>nul || (echo Python is not installed. Get it from https://www.python.org/downloads/ and tick "Add to PATH". & pause & exit /b)
if not exist ".env" (
  copy ".env.example" ".env" >nul
  echo A settings file was created: .env
  echo Open it in Notepad, paste your MyFundedPerps API key after MFP_API_KEY= and save, then run this again.
  notepad ".env"
  pause
  exit /b
)
python guard.py
pause
