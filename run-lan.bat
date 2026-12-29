@echo off
REM Run clinic-face-ai on the local network so a phone / PWA can reach it.
REM Loads .env first (like run.bat), then listens on 0.0.0.0:8000.
REM Phone address: http://<your-PC-LAN-IP>:8000  (ipconfig -> IPv4 Address)
if not exist .env (
  echo .env not found - copy .env.example to .env and put your Hormouz API key in it.
  pause
  exit /b 1
)
for /f "eol=# tokens=1,* delims==" %%a in (.env) do set %%a=%%b
python -m uvicorn app:app --reload --host 0.0.0.0 --port 8000
