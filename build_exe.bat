@echo off
cd /d "%~dp0"
taskkill /F /IM ip_webcam_studio.exe >nul 2>&1

set "CMD=python -m PyInstaller --onefile --noconsole --clean --name ip_webcam_studio --collect-all cv2"

if exist "app_icon.ico" (
    set "CMD=%CMD% --icon app_icon.ico --add-data "app_icon.ico;.""
)

if exist "cl_logo.png" (
    set "CMD=%CMD% --add-data "cl_logo.png;.""
)

%CMD% ip_webcam_studio.py

echo.
if exist "dist\ip_webcam_studio.exe" (
    echo BUILD SUCCESS: dist\ip_webcam_studio.exe
) else (
    echo BUILD FAILED
)
pause
