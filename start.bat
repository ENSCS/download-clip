@echo off
REM Double-click to start the clip downloader (Windows)
cd /d "%~dp0"
python server.py
if errorlevel 1 pause
