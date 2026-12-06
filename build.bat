@echo off
setlocal
cd /d "%~dp0"
chcp 65001 >nul
if not exist ".venv\Scripts\python.exe" (
  call install.bat
  if errorlevel 1 exit /b 1
)
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check --timeout 60 --retries 3 -r requirements.txt -r requirements-browser.txt pyinstaller
if errorlevel 1 goto failed
".venv\Scripts\python.exe" -m PyInstaller --noconfirm --clean --windowed --onefile --hidden-import=paramiko --collect-all playwright --add-data "ops_agent\android_template;ops_agent\android_template" --name AITaskAgent --distpath dist --workpath build --specpath build main.py
if errorlevel 1 goto failed
copy /y "servers.example.json" "dist\servers.example.json" >nul
echo.
echo Standalone executable: dist\AITaskAgent.exe
pause
exit /b 0
:failed
echo Build failed. Check the message above.
pause
exit /b 1

