@echo off
title ClipBot
cd /d "%~dp0"
:start
echo Starting ClipBot... (do not close this window while the app is running)
echo Checking for missing packages (first time can take a few minutes)...
python -m pip install -q --disable-pip-version-check -r requirements.txt
python -m clipbot.webapp
if %errorlevel%==42 (
  echo.
  echo ClipBot was updated - restarting...
  set CLIPBOT_NO_BROWSER=1
  goto start
)
pause
