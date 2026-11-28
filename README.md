# HTML → MP4 Studio

Batch-convert HTML animations to MP4. **Runs 100% in the browser** (no server, no uploads), so it hosts on GitHub Pages as-is.

## Deploy
1. Push this repo to GitHub (branch `main`).
2. **Settings → Pages → Build and deployment → Source: GitHub Actions**.
3. The workflow in `.github/workflows/pages.yml` publishes `index.html` to `https://<user>.github.io/<repo>/`.

## Use
Open the site in **desktop Chrome or Edge** (WebCodecs H.264). Drop HTML files or a whole folder; relative images/fonts are matched by path.
Pages exposing `render(T)` + `TOTAL` (or `window.__seek` + `window.__duration`) are captured frame-exactly; any other animated page uses a virtual clock.

## Browser-mode limits (vs. `local/`)
- Frames are rasterised from the DOM (html-to-image), so a few CSS features (e.g. `backdrop-filter`, some blend modes) can differ from real Chromium output.
- Assets are resolved from files you drop with the page; `<link rel=stylesheet>` files and assets fetched by JS (`fetch`, CSS-in-JS) are not remapped.
- Capture is main-thread bound (about 0.2 s per 1080p frame on a slow single-core machine). Long 4K renders are memory-bound (MP4 is assembled in memory).

## `local/`
The original Python + Playwright + ffmpeg version (pixel-exact Chromium capture, parallel workers). Not published to Pages. See `run.sh` / `run.bat` (needs Python 3.10+ and ffmpeg).
