@echo off
cd /d C:\Users\Administrator\Mabobot
set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1
"C:\Users\Administrator\Mabobot\.venv\Scripts\python.exe" start.py >> "C:\Users\Administrator\Mabobot\logs\app-stdout.log" 2>> "C:\Users\Administrator\Mabobot\logs\app-stderr.log"
