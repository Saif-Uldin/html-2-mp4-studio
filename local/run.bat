@echo off
REM HTML -> MP4 Studio launcher (Windows). Needs Python 3.10+ and ffmpeg on PATH.
cd /d "%~dp0"
where ffmpeg >nul 2>nul || (echo ffmpeg not found. Install it first: winget install ffmpeg & pause & exit /b 1)
if not exist .venv (
  python -m venv .venv
  .venv\Scripts\pip install -r requirements.txt
  .venv\Scripts\playwright install chromium
)
.venv\Scripts\python server.py
