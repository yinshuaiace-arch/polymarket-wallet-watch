@echo off
setlocal
cd /d "%~dp0..\.."
if not exist ".venv\Scripts\python.exe" (
  echo Missing .venv. Run deploy\windows\install.ps1 first.
  exit /b 1
)
if not exist ".env" (
  echo Missing .env. Copy .env.example to .env and fill keys.
  exit /b 1
)
echo Starting polymarket daemon in %CD%
".venv\Scripts\python.exe" daily_rotate.py --daemon
