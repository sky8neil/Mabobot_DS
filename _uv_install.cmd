@echo off
cd /d C:\Users\Administrator\Mabobot
"C:\Users\Administrator\.local\bin\uv.exe" pip install -r requirements.txt --python .venv\Scripts\python.exe > pip-install.log 2>&1
echo done rc=%ERRORLEVEL% >> pip-install.log

