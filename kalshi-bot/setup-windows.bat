@echo off
title Kalshi bot setup
cd /d "%~dp0"
echo.
echo  Setting up the Kalshi bot. This takes about a minute...
echo.
python -m pip install --quiet --disable-pip-version-check -r requirements.txt || goto :err
if not exist .env copy .env.example .env >nul
python -m kalshi_bot install-shortcuts || goto :err
echo.
echo  Done! Starting the bot and opening the dashboard in your browser...
python -m kalshi_bot start || goto :err
echo.
echo  You can close this window. From now on use the "Kalshi Bot" icon on your desktop.
timeout /t 15
exit /b 0
:err
echo.
echo  Something went wrong. Take a photo of this window and send it to Claude.
pause
exit /b 1
