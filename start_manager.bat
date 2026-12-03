@echo off
chcp 65001 >nul
cd /d "%~dp0"
where pythonw.exe >nul 2>nul
if errorlevel 1 (
  echo [ERROR] pythonw.exe 不在 PATH 里。
  echo         装 Python 3.10+ 时请勾选 "Add python.exe to PATH"，
  echo         或者把最后一行里的 pythonw.exe 改成绝对路径。
  pause
  exit /b 1
)
echo ==========================================
echo   svc_tray - local service manager
echo   panel: http://127.0.0.1:8766   (tray icon, bottom-right)
echo ==========================================
start "" pythonw.exe "%~dp0manager.py"
