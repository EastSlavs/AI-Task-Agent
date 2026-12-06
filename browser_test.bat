@echo off
setlocal
cd /d "%~dp0"
chcp 65001 >nul
if not exist ".venv\Scripts\python.exe" (
  echo Run install.bat and install_browser.bat first.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" -X utf8 -u tools\browser_smoke_test.py %*
if errorlevel 1 (
  echo Browser test failed. Read the details above.
  pause
  exit /b 1
)
pause
