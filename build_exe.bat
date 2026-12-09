@echo off
title Build E-Wallets Unified POS for Windows 7-11
echo ==============================================
echo 1. Checking Python PATH...
echo ==============================================
set PATH=%PATH%;C:\Users\%USERNAME%\AppData\Local\Programs\Python\Python38;C:\Users\%USERNAME%\AppData\Local\Programs\Python\Python38\Scripts;C:\Program Files\Python38;C:\Program Files\Python38\Scripts;C:\Python38;C:\Python38\Scripts

echo ==============================================
echo 2. Ensuring pip and pinned requirements...
echo ==============================================
python -m ensurepip --upgrade
python -m pip install --upgrade "pip<25.1"
python -m pip install -r requirements-dev.txt

echo ==============================================
echo 3. Running unit tests...
echo ==============================================
python -m pytest -q
if errorlevel 1 (
    echo Unit tests FAILED. Aborting build.
    pause
    exit /b 1
)

echo ==============================================
echo 4. Compiling Application...
echo ==============================================
python -m PyInstaller --onefile --noconsole --name "POS_App_Final" --collect-all escpos --collect-submodules usb --hidden-import plyer.platforms.win.notification pos_app.py

echo ==============================================
echo 5. Running EXE smoke test (--selftest)...
echo ==============================================
dist\POS_App_Final.exe --selftest
if errorlevel 1 (
    echo Selftest FAILED! Check selftest_error.txt
    if exist selftest_error.txt type selftest_error.txt
    pause
    exit /b 1
)

echo ==============================================
echo DONE! Verified executable: dist\POS_App_Final.exe
echo ==============================================
pause
