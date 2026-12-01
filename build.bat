@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ==== Yealink Dialer - build ====
where python >nul 2>nul
if errorlevel 1 (
  echo Python is not installed. Download it from https://www.python.org/downloads/
  echo During setup, check "Add python.exe to PATH".
  pause
  exit /b 1
)
python -m pip install --upgrade pip
python -m pip install -r requirements.txt pyinstaller
python -m PyInstaller --noconfirm --onefile --noconsole --name YealinkDialer yealink_dialer.py
if errorlevel 1 ( echo BUILD FAILED & pause & exit /b 1 )
echo.
echo Done! The program is at: %~dp0dist\YealinkDialer.exe
explorer "%~dp0dist"
pause
