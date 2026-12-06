@echo off
setlocal
cd /d "%~dp0"
chcp 65001 >nul
if not exist ".venv\Scripts\python.exe" (
  echo Please run install.bat first.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" -X utf8 -u tools\android_smoke_test.py %*
set result=%errorlevel%
pause
exit /b %result%
