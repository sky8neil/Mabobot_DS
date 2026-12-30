@echo off
cd /d C:\Users\Administrator\Mabobot
set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1
"C:\Users\Administrator\Mabobot\.venv\Scripts\python.exe" wx_bot.py >> "C:\Users\Administrator\Mabobot\logs\bot-stdout.log" 2>> "C:\Users\Administrator\Mabobot\logs\bot-stderr.log"
