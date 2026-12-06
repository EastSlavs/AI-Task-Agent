@echo off
setlocal
cd /d "%~dp0"
chcp 65001 >nul
title AI Task Agent - Install
if exist ".venv\Scripts\python.exe" goto dependencies

where py.exe >nul 2>nul
if errorlevel 1 goto try_python
py -3.11 -m venv .venv
if exist ".venv\Scripts\python.exe" goto dependencies
py -3.12 -m venv .venv
if exist ".venv\Scripts\python.exe" goto dependencies
:try_python
python -m venv .venv
if not exist ".venv\Scripts\python.exe" goto python_failed

:dependencies
echo Installing into the project .venv only...
if exist "wheelhouse\*.whl" (
  ".venv\Scripts\python.exe" -m pip install --no-index --find-links=wheelhouse -r requirements.txt
) else (
  ".venv\Scripts\python.exe" -m pip install --disable-pip-version-check --timeout 60 --retries 3 -r requirements.txt
)
if errorlevel 1 goto dependency_failed
".venv\Scripts\python.exe" -c "import tkinter, paramiko; print('GUI and SSH dependencies OK')"
if errorlevel 1 goto dependency_failed
echo.
".venv\Scripts\python.exe" -X utf8 tools\create_launcher.py
if errorlevel 1 (
  echo Installation complete. Optional launcher generation failed. Run start.bat.
) else (
  echo Installation complete. Run start.bat or the generated AITaskAgent.exe.
)
echo Optional browser tools: run install_browser.bat.
pause
exit /b 0

:python_failed
echo Please install Python 3.11 or 3.12 with Tcl/Tk support, then rerun this file.
pause
exit /b 1

:dependency_failed
echo SSH dependencies could not be installed. Check the network or provide wheelhouse.
echo If .venv exists, local mode can still be started with start.bat.
pause
exit /b 1

