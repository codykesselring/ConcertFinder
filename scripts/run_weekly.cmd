@echo off
rem Runs the weekly job. stderr is overwritten each run (only interpreter-level crashes land there), so it cannot grow. The working directory matters: .env and the SQLite database are relative to it.
cd /d "%~dp0.."
if not exist logs mkdir logs
set PYTHONPATH=src
".venv\Scripts\python.exe" -m concerts.weekly %* 2> "logs\weekly.stderr.log"
exit /b %ERRORLEVEL%
