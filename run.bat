@echo off
REM Usage: run.bat VIDEO_ID_OR_URL [--threshold 30] ...
cd /d "%~dp0"
".venv\Scripts\python.exe" bot.py %*
pause
