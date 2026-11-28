# HTML → MP4 Studio

Batch-convert HTML animations to MP4 with a browser UI.

## Run
1. Install **Python 3.10+** and **ffmpeg** (`brew install ffmpeg`, `apt install ffmpeg`, or `winget install ffmpeg`).
2. Start it: `./run.sh` (macOS/Linux) or double-click `run.bat` (Windows).
   First run creates a virtualenv and downloads Chromium automatically.
3. Open http://127.0.0.1:8765

## Use
- Drop HTML files **or a whole folder** on the page (images/fonts beside the HTML travel with it),
  or type a folder path and press *Add* (tick *subfolders* to recurse).
- Each file is analysed automatically: capture mode, length, and any **missing files**
  (e.g. doctor photos) which you can attach one by one, saved under the exact name the page expects.
- Click a file to scrub a live preview and tweak its settings; *Defaults* tab sets them for new files.
- *Render all ready* runs the queue. Results appear in the output folder; use ▶ Play / Download in the UI.

## How it captures
| Mode | When | How |
|---|---|---|
| **Exact timeline** | page exposes `render(T)` + `TOTAL` (or `window.__seek(t)` + `window.__duration`) | rAF is frozen and the page is asked to draw every exact moment. Frame-perfect. |
| **Virtual clock** | any other animated page | timers, rAF, Date and CSS animations are driven by a virtual clock. Length is read from CSS animations, or set *End at*. |

Output: H.264, yuv420p, Rec.709 colour, faststart. Optional looping background audio with fade-out.
*Parallel browsers* splits one video across several Chromium instances (roughly 1 per CPU core).

## Files
`engine.py` render engine · `server.py` queue + API · `static/index.html` UI · `workspace/` uploads and default output
