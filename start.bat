@echo off
chcp 65001 >nul
cd /d "%~dp0"
where python >nul 2>nul
if errorlevel 1 (
  echo [SlowQuery Lab] 未找到 python。请安装 Python 3.9 或更高版本，并勾选 "Add python.exe to PATH"。
  pause
  exit /b 1
)
set PYTHONIOENCODING=utf-8
python app.py --open %*
if errorlevel 1 pause
