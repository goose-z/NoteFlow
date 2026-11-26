@echo off
setlocal
cd /d "%~dp0"

if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" build.py
    exit /b %errorlevel%
)

python build.py
exit /b %errorlevel%
