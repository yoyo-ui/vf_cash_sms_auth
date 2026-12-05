@echo off
title Build Final E-Wallets POS for Windows 7
echo ==============================================
echo 1. Fixing Python PATH automatically...
echo ==============================================
set PATH=%PATH%;C:\Users\%USERNAME%\AppData\Local\Programs\Python\Python38;C:\Users\%USERNAME%\AppData\Local\Programs\Python\Python38\Scripts;C:\Program Files\Python38;C:\Program Files\Python38\Scripts;C:\Python38;C:\Python38\Scripts

echo ==============================================
echo 2. Fixing missing PIP module...
echo ==============================================
python -m ensurepip --upgrade
python -m pip install --upgrade pip

echo ==============================================
echo 3. Installing requirements...
echo ==============================================
python -m pip install pyinstaller
python -m pip install pyserial plyer gspread oauth2client flask werkzeug

echo ==============================================
echo 4. IMPORTANT: Uninstalling faulty escpos and replacing with working branch...
echo ==============================================
python -m pip uninstall -y python-escpos
python -m pip install git+https://github.com/python-escpos/python-escpos.git@master

echo ==============================================
echo 5. Compiling Application (Adding hidden dependencies)...
echo ==============================================
python -m PyInstaller --onefile --noconsole --name "POS_App_Final" --hidden-import="escpos" --hidden-import="escpos.printer" --collect-all escpos pos_app.py

echo ==============================================
echo DONE!
echo Check the 'dist' folder for POS_App_Final.exe
echo ==============================================
pause
