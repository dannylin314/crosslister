@echo off
REM Start CrossLister. Double-click this file, or run it from a terminal.
REM Binds to 0.0.0.0 so your phone can reach it at http://<PC-WiFi-IP>:8321
cd /d "%~dp0"
echo Starting CrossLister on http://localhost:8321  (phone: http://<your-PC-IP>:8321)
echo Press Ctrl+C to stop.
.venv\Scripts\python.exe -m uvicorn app.main:app --host 0.0.0.0 --port 8321 --reload --reload-dir app
pause
