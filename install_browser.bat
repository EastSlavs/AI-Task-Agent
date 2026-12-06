@echo off
setlocal
cd /d "%~dp0"
chcp 65001 >nul
title AI Task Agent - Install browser tools
if exist ".venv\Scripts\python.exe" goto dependencies
call install.bat
if errorlevel 1 goto failed

:dependencies
echo Installing browser tools into the existing project .venv...
if exist "wheelhouse\*playwright*.whl" (
  ".venv\Scripts\python.exe" -m pip install --no-index --find-links=wheelhouse -r requirements-browser.txt
) else (
  ".venv\Scripts\python.exe" -m pip install --disable-pip-version-check --timeout 60 --retries 3 -r requirements-browser.txt
)
if errorlevel 1 goto failed
".venv\Scripts\python.exe" -c "from playwright.async_api import async_playwright; print('Playwright import OK')"
if errorlevel 1 goto failed
if /i "%~1"=="--chromium" (
  ".venv\Scripts\python.exe" -m playwright install chromium
  if errorlevel 1 goto failed
)
echo.
echo Browser tools installed. Use your installed Edge or Chrome.
echo Optional bundled Chromium: install_browser.bat --chromium
echo Start the agent with start.bat or the generated AITaskAgent.exe.
pause
exit /b 0

:failed
echo Browser dependency installation failed. Check network, Python and wheelhouse.
echo The existing command and SSH features remain available if the .venv is intact.
pause
exit /b 1
