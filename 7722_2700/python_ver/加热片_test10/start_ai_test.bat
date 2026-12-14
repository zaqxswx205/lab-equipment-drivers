@echo off
cd /d "%~dp0"
if exist "C:\ProgramData\anaconda3\python.exe" (
  "C:\ProgramData\anaconda3\python.exe" app.py --no-load-test %*
) else (
  python app.py --no-load-test %*
)
if errorlevel 1 pause
