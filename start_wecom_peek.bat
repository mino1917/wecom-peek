@echo off
cd /d "%~dp0"
where pythonw >nul 2>nul
if %errorlevel%==0 (
  start "" pythonw app\wecom_peek.py
) else (
  python app\wecom_peek.py
)
