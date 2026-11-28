#!/bin/sh
# HTML -> MP4 Studio launcher (macOS / Linux)
cd "$(dirname "$0")"
command -v ffmpeg >/dev/null || { echo "ffmpeg not found. Install it first (brew install ffmpeg / apt install ffmpeg)."; exit 1; }
[ -d .venv ] || { python3 -m venv .venv && .venv/bin/pip install -r requirements.txt && .venv/bin/playwright install chromium; }
exec .venv/bin/python server.py
