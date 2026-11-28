@echo off
chcp 65001 > nul
REM myAISky backend server launcher (run from anywhere)
cd /d "%~dp0"
echo myAISky server: http://127.0.0.1:8000  (docs: /docs)
py -m uvicorn backend.main:app --reload --host 127.0.0.1 --port 8000
pause
