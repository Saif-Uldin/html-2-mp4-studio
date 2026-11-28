"""
engine.py - HTML -> MP4 render engine.

Two capture modes (picked automatically per file):

  seek   The page exposes a time-driven render function (e.g. `render(T)` plus a
         `TOTAL` duration, or `window.__seek(t)` plus `window.__duration`).
         The engine freezes requestAnimationFrame and asks the page to draw
         every exact moment itself. Frame-perfect, fast, no dropped frames.

  clock  Any other animated HTML. A virtual clock (Playwright `page.clock`)
         drives timers / rAF / Date, and CSS animations are pinned to the same
         timeline, so output is deterministic even though the page was never
         written for video.

Frames are captured by headless Chromium and piped into ffmpeg (H.264).
Long files can be split across several browser workers and stitched together.
"""
from __future__ import annotations

import base64
import os
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, asdict, fields
from pathlib import Path
from typing import Callable, Optional

from playwright.sync_api import sync_playwright

RESOLUTIONS = {
    "720p": dict(w=1280, h=720, dsf=1, label="1280x720"),
    "1080p": dict(w=1920, h=1080, dsf=1, label="1920x1080"),
    "4k": dict(w=1920, h=1080, dsf=2, label="3840x2160"),
    "portrait": dict(w=1080, h=1920, dsf=1, label="1080x1920 portrait"),
}
QUALITY = {  # name -> (x264 preset, crf)
    "draft": ("veryfast", 27),
    "standard": ("medium", 20),
    "high": ("slow", 16),
}
BROWSER_ARGS = [
    "--force-color-profile=srgb",
    "--font-render-hinting=none",
    "--hide-scrollbars",
    "--disable-lcd-text",
    "--autoplay-policy=no-user-gesture-required",
]
DEFAULT_CLOCK_SECONDS = 10.0
CLOCK_BASE_MS = 5000


@dataclass
class Settings:
    resolution: str = "1080p"
    fps: int = 30
    quality: str = "standard"
    start: float = 0.0
    end: Optional[float] = None       # None = auto-detect
    mode: str = "auto"                # auto | seek | clock
    workers: int = 1
    audio: Optional[str] = None       # path to an audio file (looped / faded)

    @classmethod
    def from_dict(cls, d: dict) -> "Settings":
        names = {f.name for f in fields(cls)}
        s = cls(**{k: v for k, v in (d or {}).items() if k in names})
        s.fps = int(min(120, max(1, int(s.fps))))
        s.workers = int(min(8, max(1, int(s.workers))))
        s.start = max(0.0, float(s.start or 0))
        s.end = float(s.end) if s.end not in (None, "", 0) else None
        if s.resolution not in RESOLUTIONS:
            s.resolution = "1080p"
        if s.quality not in QUALITY:
            s.quality = "standard"
        if s.mode not in ("auto", "seek", "clock"):
            s.mode = "auto"
        s.audio = s.audio or None
        return s

    def to_dict(self) -> dict:
        return asdict(self)


class Cancelled(Exception):
    pass


# --------------------------------------------------------------------------
# Page session
# --------------------------------------------------------------------------
_DETECT_JS = """() => {
  const out = {seek: null, duration: null, title: document.title || ''};
  let fn = null;
  if (typeof window.__seek === 'function') fn = 'window.__seek';
  else { try { if (typeof render === 'function') fn = 'render'; } catch (e) {} }
  out.seek = fn;
  let d = null;
  if (typeof window.__duration === 'number') d = window.__duration;
  else { try { if (typeof TOTAL === 'number') d = TOTAL; } catch (e) {} }
  if (d == null) { try { if (typeof DURATION === 'number') d = DURATION; } catch (e) {} }
  out.duration = d;
  return out;
}"""

_WAIT_ASSETS_JS = """async () => {
  try { await document.fonts.ready; } catch (e) {}
  const imgs = [...document.images].filter(i => !i.complete);
  await Promise.all(imgs.map(i => new Promise(r => { i.onload = i.onerror = r; })));
}"""

_PIN_ANIM_JS = """(ms) => {
  for (const a of document.getAnimations()) {
    if (typeof CSSAnimation !== 'undefined' && !(a instanceof CSSAnimation)) continue;
    try { a.pause(); a.currentTime = ms; } catch (e) {}
  }
}"""

_ANIM_END_JS = """() => {
  let m = 0;
  for (const a of document.getAnimations()) {
    try {
      const t = a.effect.getComputedTiming();
      if (isFinite(t.endTime)) m = Math.max(m, t.endTime);
    } catch (e) {}
  }
  return m / 1000;
}"""


class Session:
    """One headless Chromium page that can be positioned at any time T."""

    def __init__(self, pw, path: str, resolution: str = "1080p", mode: str = "auto",
                 fps: int = 30):
        self.pw, self.path, self.resolution = pw, str(path), resolution
        self.req_mode, self.fps = mode, fps
        self.mode = None
        self.info: dict = {}
        self.failed: list[str] = []
        self.errors: list[str] = []
        self.browser = self.ctx = self.page = self.cdp = None
        self._clock_ms = 0.0

    # -- lifecycle ---------------------------------------------------------
    def _launch(self, stub_raf: bool, use_clock: bool):
        self.close()
        r = RESOLUTIONS[self.resolution]
        self.browser = self.pw.chromium.launch(args=BROWSER_ARGS)
        self.ctx = self.browser.new_context(
            viewport={"width": r["w"], "height": r["h"]}, device_scale_factor=r["dsf"])
        self.page = self.ctx.new_page()
        self.failed, self.errors = [], []
        self.page.on("requestfailed", lambda rq: self.failed.append(rq.url))
        self.page.on("pageerror", lambda e: self.errors.append(str(e)[:200]))
        if stub_raf:
            self.page.add_init_script(
                "window.requestAnimationFrame=function(){return 0};"
                "window.cancelAnimationFrame=function(){};")
        if use_clock:
            self.page.clock.install(time=0)
            self.page.clock.pause_at(CLOCK_BASE_MS)   # frozen BEFORE load => deterministic
        self.page.goto(Path(self.path).resolve().as_uri(), wait_until="load")
        try:
            src = Path(self.path).read_text(encoding="utf-8", errors="ignore")
        except Exception:
            src = ""
        if "__ready" in src:                       # page signals when fonts/layout are done
            deadline = time.time() + 8
            while time.time() < deadline and not self.page.evaluate("window.__ready===true"):
                time.sleep(0.1)
        self.page.evaluate(_WAIT_ASSETS_JS)
        time.sleep(0.5)                            # let load-time CSS transitions settle
        self.cdp = self.ctx.new_cdp_session(self.page)

    def open(self) -> dict:
        want = self.req_mode
        det = None
        if want in ("auto", "seek"):
            self._launch(stub_raf=True, use_clock=False)
            det = self.page.evaluate(_DETECT_JS)
            if det["seek"] and det["duration"]:
                self.mode, self.seek_fn = "seek", det["seek"]
            elif want == "seek":
                raise RuntimeError("Seek mode requested but the page has no render(T)/TOTAL "
                                   "or window.__seek/__duration hooks.")
        if self.mode is None:
            self._launch(stub_raf=False, use_clock=True)
            self._clock_ms = CLOCK_BASE_MS
            self.mode = "clock"
            self.page.clock.run_for(100)          # flush startup timers / first rAF
            self._clock_ms += 100
            det = det or {"title": self.page.title(), "duration": None}
            det["duration"] = det.get("duration") or None
            anim_end = self.page.evaluate(_ANIM_END_JS)
            det["detected_from"] = "animations" if anim_end else "default"
            det["duration"] = round(anim_end, 2) if anim_end else DEFAULT_CLOCK_SECONDS
        else:
            det["detected_from"] = "page timeline"
        self._t0_clock = self._clock_ms
        self.info = {
            "mode": self.mode,
            "duration": float(det["duration"]),
            "title": det.get("title", ""),
            "detected_from": det["detected_from"],
            "missing": sorted({u for u in self.failed if u.startswith("file:")}),
            "errors": self.errors[:5],
        }
        return self.info

    def close(self):
        try:
            if self.browser:
                self.browser.close()
        except Exception:
            pass
        self.browser = self.ctx = self.page = self.cdp = None

    # -- positioning & capture --------------------------------------------
    def seek(self, t: float):
        if self.mode == "seek":
            self.page.evaluate(f"(T) => {self.seek_fn}(T)", t)
        else:
            target = int(round(self._t0_clock + t * 1000.0))
            delta = target - int(self._clock_ms)
            if delta > 0:
                self.page.clock.run_for(delta)
                self._clock_ms = target
            self.page.evaluate(_PIN_ANIM_JS, t * 1000.0)

    def shot(self, fmt: str = "png") -> bytes:
        params = {"format": fmt, "fromSurface": True}
        if fmt == "png":
            params["optimizeForSpeed"] = True
        else:
            params["quality"] = 92
        return base64.b64decode(self.cdp.send("Page.captureScreenshot", params)["data"])


# --------------------------------------------------------------------------
# Probe
# --------------------------------------------------------------------------
def probe(path: str, mode: str = "auto", resolution: str = "1080p") -> dict:
    with sync_playwright() as pw:
        s = Session(pw, path, resolution, mode)
        try:
            return s.open()
        finally:
            s.close()


# --------------------------------------------------------------------------
# Render
# --------------------------------------------------------------------------
def _ffmpeg_encode_cmd(fps: int, quality: str, out: str, png: bool = True) -> list[str]:
    preset, crf = QUALITY[quality]
    return [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-f", "image2pipe", "-framerate", str(fps), "-c:v", "png" if png else "mjpeg", "-i", "-",
        "-vf", "scale=out_color_matrix=bt709:out_range=tv,format=yuv420p,"
               "pad=ceil(iw/2)*2:ceil(ih/2)*2",
        "-c:v", "libx264", "-preset", preset, "-crf", str(crf), "-r", str(fps),
        "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
        "-g", str(fps * 2), "-an", out,
    ]


def _unique_path(directory: Path, stem: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    p = directory / f"{stem}.mp4"
    n = 1
    while p.exists():
        p = directory / f"{stem}-{n}.mp4"
        n += 1
    return p


def render(path: str, settings: Settings, out_dir: str, info: dict,
           progress: Callable[[int, int, str], None], cancel: threading.Event,
           name: Optional[str] = None) -> dict:
    """Render `path` to an MP4 in `out_dir`. Returns {output, frames, seconds}."""
    st = settings
    mode = st.mode if st.mode != "auto" else info["mode"]
    end = st.end or info["duration"]
    if end <= st.start:
        raise ValueError("End time must be greater than start time.")
    total = max(1, int(round((end - st.start) * st.fps)))
    workers = max(1, min(st.workers, total // max(1, st.fps)))
    tmp = Path(tempfile.mkdtemp(prefix="h2m_"))
    done = [0]
    lock = threading.Lock()
    errors: list[str] = []
    local_cancel = threading.Event()
    t_begin = time.time()

    per = total // workers
    ranges = [(i * per, total if i == workers - 1 else (i + 1) * per) for i in range(workers)]

    def worker(i: int, a: int, b: int):
        ff = None
        try:
            with sync_playwright() as pw:
                s = Session(pw, path, st.resolution, mode, st.fps)
                s.open()
                seg = tmp / f"seg{i:02d}.mp4"
                log = open(tmp / f"ff{i}.log", "wb")
                ff = subprocess.Popen(_ffmpeg_encode_cmd(st.fps, st.quality, str(seg)),
                                      stdin=subprocess.PIPE, stderr=log)
                for k in range(a, b):
                    if cancel.is_set() or local_cancel.is_set():
                        raise Cancelled()
                    s.seek(st.start + k / st.fps)
                    ff.stdin.write(s.shot("png"))
                    with lock:
                        done[0] += 1
                ff.stdin.close()
                if ff.wait() != 0:
                    log.flush()
                    raise RuntimeError("ffmpeg failed: " + (tmp / f"ff{i}.log").read_text()[-400:])
                s.close()
        except Cancelled:
            pass
        except Exception as e:  # noqa: BLE001
            errors.append(f"{type(e).__name__}: {e}")
            local_cancel.set()
        finally:
            if ff and ff.poll() is None:
                ff.kill()

    threads = [threading.Thread(target=worker, args=(i, a, b), daemon=True)
               for i, (a, b) in enumerate(ranges)]
    try:
        for t in threads:
            t.start()
        while any(t.is_alive() for t in threads):
            progress(done[0], total, "rendering")
            time.sleep(0.3)
        for t in threads:
            t.join()
        if cancel.is_set():
            raise Cancelled()
        if errors:
            raise RuntimeError(errors[0])

        progress(total, total, "finishing")
        stem = name or Path(path).stem
        out = _unique_path(Path(out_dir), stem)
        listing = tmp / "list.txt"
        listing.write_text("".join(f"file '{(tmp / f'seg{i:02d}.mp4').as_posix()}'\n"
                                   for i in range(workers)))
        dur = total / st.fps
        cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
               "-f", "concat", "-safe", "0", "-i", str(listing)]
        if st.audio:
            cmd += ["-stream_loop", "-1", "-i", st.audio, "-map", "0:v", "-map", "1:a",
                    "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
                    "-af", f"afade=t=out:st={max(0, dur - 1.2):.2f}:d=1.2", "-t", f"{dur:.3f}"]
        else:
            cmd += ["-c", "copy"]
        cmd += ["-movflags", "+faststart", str(out)]
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError("ffmpeg mux failed: " + r.stderr[-400:])
        return {"output": str(out), "frames": total, "seconds": round(time.time() - t_begin, 1),
                "mode": mode, "video_seconds": round(dur, 2)}
    finally:
        local_cancel.set()
        shutil.rmtree(tmp, ignore_errors=True)


def preview_frame(sess: Session, t: float, fmt: str = "jpeg") -> bytes:
    sess.seek(t)
    return sess.shot(fmt)


if __name__ == "__main__":  # quick CLI: python engine.py in.html [out_dir] [seconds]
    import sys
    src = sys.argv[1]
    outd = sys.argv[2] if len(sys.argv) > 2 else "."
    secs = float(sys.argv[3]) if len(sys.argv) > 3 else None
    inf = probe(src)
    print("probe:", inf)
    cfg = Settings.from_dict({"end": secs, "quality": "draft", "fps": 30, "resolution": "720p"})
    res = render(src, cfg, outd, inf,
                 lambda d, t, s: print(f"\r{s} {d}/{t}", end="", flush=True), threading.Event())
    print("\n", res)
