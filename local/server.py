"""
server.py - local web UI + job queue for the HTML -> MP4 engine.

    python server.py            ->  http://127.0.0.1:8765
    H2M_PORT=9000 H2M_HOST=0.0.0.0 python server.py

Runs on your own machine (binds to localhost by default).
"""
from __future__ import annotations

import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import unquote, urlparse

from flask import Flask, Response, abort, jsonify, request, send_file, send_from_directory
from playwright.sync_api import sync_playwright

import engine

ROOT = Path(__file__).resolve().parent
WORK = Path(os.environ.get("H2M_WORK", ROOT / "workspace")).resolve()
(WORK / "uploads").mkdir(parents=True, exist_ok=True)
(WORK / "audio").mkdir(parents=True, exist_ok=True)

CONFIG = {
    "output_dir": str(WORK / "output"),
    "defaults": engine.Settings().to_dict(),
}
CONFIG["defaults"]["workers"] = max(1, min(4, (os.cpu_count() or 2) // 2))

JOBS: dict[str, "Job"] = {}
ORDER: list[str] = []
LOCK = threading.RLock()


# --------------------------------------------------------------------------
class Job:
    def __init__(self, path: str, settings: dict):
        self.id = uuid.uuid4().hex[:10]
        self.path = path
        self.name = Path(path).stem
        self.settings = engine.Settings.from_dict(settings)
        self.info: dict = {}
        self.status = "probing"
        self.error = ""
        self.done = 0
        self.total = 0
        self.stage = ""
        self.t_start = 0.0
        self.t_end = 0.0
        self.result: dict = {}
        self.cancel = threading.Event()
        self.added = time.time()
        self.rev = 0

    def public(self) -> dict:
        elapsed = (self.t_end or time.time()) - self.t_start if self.t_start else 0
        rate = self.done / elapsed if elapsed > 1 and self.done else 0
        eta = (self.total - self.done) / rate if rate and self.status == "rendering" else None
        info = self.info or {}
        base = Path(self.path).parent.resolve()
        missing = []
        for u in info.get("missing", []):
            fp = Path(unquote(urlparse(u).path))
            try:
                missing.append(str(fp.relative_to(base)))
            except ValueError:
                missing.append(str(fp))
        return {
            "missing": missing, "rev": self.rev,
            "id": self.id, "name": self.name, "file": Path(self.path).name,
            "folder": str(Path(self.path).parent), "status": self.status, "error": self.error,
            "settings": self.settings.to_dict(), "info": info,
            "done": self.done, "total": self.total, "stage": self.stage,
            "fps_speed": round(rate, 1), "eta": round(eta) if eta else None,
            "elapsed": round(elapsed, 1),
            "result": self.result,
            "has_output": bool(self.result.get("output") and Path(self.result["output"]).exists()),
        }


def add_job(path: str) -> Job:
    job = Job(path, CONFIG["defaults"])
    with LOCK:
        JOBS[job.id] = job
        ORDER.append(job.id)
    PROBE_Q.put(job.id)
    return job


# --------------------------------------------------------------------------
# Probe worker (one browser at a time)
# --------------------------------------------------------------------------
PROBE_Q: "queue.Queue[str]" = queue.Queue()


def probe_loop():
    while True:
        jid = PROBE_Q.get()
        job = JOBS.get(jid)
        if not job:
            continue
        job.status, job.error = "probing", ""
        try:
            job.info = engine.probe(job.path, job.settings.mode if job.settings.mode != "auto" else "auto",
                                    job.settings.resolution)
            job.total = int(round(((job.settings.end or job.info["duration"]) - job.settings.start)
                                  * job.settings.fps))
            job.status = "ready"
        except Exception as e:  # noqa: BLE001
            job.status, job.error = "error", f"{type(e).__name__}: {e}"


# --------------------------------------------------------------------------
# Render queue (jobs run one after another; each job can use several workers)
# --------------------------------------------------------------------------
RUN_Q: "queue.Queue[str]" = queue.Queue()


def run_loop():
    while True:
        jid = RUN_Q.get()
        job = JOBS.get(jid)
        if not job or job.status != "queued":
            continue
        job.cancel.clear()
        job.status, job.error, job.done = "rendering", "", 0
        job.t_start, job.t_end = time.time(), 0.0
        st = job.settings
        job.total = int(round(((st.end or job.info["duration"]) - st.start) * st.fps))

        def prog(done, total, stage, job=job):
            job.done, job.total, job.stage = done, total, stage
            job.status = "finishing" if stage == "finishing" else "rendering"

        try:
            job.result = engine.render(job.path, st, CONFIG["output_dir"], job.info, prog,
                                       job.cancel, name=job.name)
            job.status, job.done = "done", job.total
        except engine.Cancelled:
            job.status = "cancelled"
        except Exception as e:  # noqa: BLE001
            job.status, job.error = "error", f"{type(e).__name__}: {e}"
        job.t_end = time.time()


# --------------------------------------------------------------------------
# Preview worker: keeps one page open so scrubbing is fast
# --------------------------------------------------------------------------
class Previewer(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self.q: "queue.Queue" = queue.Queue()

    def request(self, path: str, mode: str, t: float, rev: int = 0, timeout: float = 90) -> dict:
        ev, box = threading.Event(), {}
        self.q.put((path, mode, t, rev, ev, box))
        ev.wait(timeout)
        return box

    def run(self):
        with sync_playwright() as pw:
            sess, key = None, None
            while True:
                path, mode, t, rev, ev, box = self.q.get()
                try:
                    k = (path, mode, os.path.getmtime(path), rev)
                    if sess is None or k != key or mode == "clock":
                        if sess:
                            sess.close()
                        sess = engine.Session(pw, path, "720p", mode)
                        sess.open()
                        key = k
                    box["data"] = engine.preview_frame(sess, t)
                    if mode == "clock":
                        sess.close()
                        sess = None
                except Exception as e:  # noqa: BLE001
                    box["error"] = f"{type(e).__name__}: {e}"
                    try:
                        sess and sess.close()
                    except Exception:
                        pass
                    sess, key = None, None
                ev.set()


PREVIEW = Previewer()


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------
app = Flask(__name__, static_folder=str(ROOT / "static"), static_url_path="/static")


def job_or_404(jid: str) -> Job:
    j = JOBS.get(jid)
    if not j:
        abort(404)
    return j


def safe_rel(p: str) -> Path:
    parts = [x for x in Path(p.replace("\\", "/")).parts if x not in ("", ".", "..", "/")]
    return Path(*parts) if parts else Path("file")


@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.get("/api/config")
def get_config():
    return jsonify({
        **CONFIG, "cpu_count": os.cpu_count() or 1,
        "resolutions": {k: v["label"] for k, v in engine.RESOLUTIONS.items()},
        "qualities": list(engine.QUALITY),
        "ffmpeg": bool(shutil.which("ffmpeg")),
    })


@app.post("/api/config")
def set_config():
    d = request.get_json(force=True)
    if d.get("output_dir"):
        p = Path(d["output_dir"]).expanduser()
        p.mkdir(parents=True, exist_ok=True)
        CONFIG["output_dir"] = str(p.resolve())
    if "defaults" in d:
        CONFIG["defaults"] = engine.Settings.from_dict({**CONFIG["defaults"], **d["defaults"]}).to_dict()
    return get_config()


@app.post("/api/upload")
def upload():
    files = request.files.getlist("files")
    paths = request.form.getlist("paths")
    if not files:
        return jsonify(error="No files received"), 400
    batch = WORK / "uploads" / uuid.uuid4().hex[:8]
    htmls = []
    for i, f in enumerate(files):
        rel = safe_rel(paths[i] if i < len(paths) and paths[i] else f.filename)
        dest = batch / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        f.save(dest)
        if dest.suffix.lower() in (".html", ".htm"):
            htmls.append(dest)
    if not htmls:
        return jsonify(error="No .html files in that upload"), 400
    return jsonify(jobs=[add_job(str(h)).public() for h in sorted(htmls)])


@app.post("/api/scan")
def scan():
    d = request.get_json(force=True)
    root = Path(d.get("path", "")).expanduser()
    if not root.exists():
        return jsonify(error=f"Path not found: {root}"), 400
    if root.is_file():
        found = [root]
    else:
        it = root.rglob("*") if d.get("recursive") else root.glob("*")
        found = sorted(p for p in it if p.suffix.lower() in (".html", ".htm")
                       and not any(part.startswith(".") or part == "node_modules"
                                   for part in p.relative_to(root).parts))
    if not found:
        return jsonify(error="No .html files found there"), 400
    return jsonify(jobs=[add_job(str(p.resolve())).public() for p in found])


@app.post("/api/audio")
def upload_audio():
    f = request.files.get("file")
    if not f:
        return jsonify(error="No file"), 400
    dest = WORK / "audio" / f"{uuid.uuid4().hex[:6]}-{safe_rel(f.filename).name}"
    f.save(dest)
    return jsonify(path=str(dest), name=safe_rel(f.filename).name)


@app.get("/api/jobs")
def list_jobs():
    with LOCK:
        return jsonify(jobs=[JOBS[i].public() for i in ORDER if i in JOBS])


@app.patch("/api/jobs/<jid>")
def patch_job(jid):
    j = job_or_404(jid)
    if j.status in ("rendering", "finishing", "queued"):
        return jsonify(error="Job is busy"), 409
    d = request.get_json(force=True)
    old_mode = j.settings.mode
    if "settings" in d:
        j.settings = engine.Settings.from_dict({**j.settings.to_dict(), **d["settings"]})
    if d.get("name"):
        j.name = str(d["name"]).strip()[:120] or j.name
    if j.info and j.settings.mode != old_mode:
        j.status = "probing"
        PROBE_Q.put(j.id)
    elif j.info:
        j.total = int(round(((j.settings.end or j.info["duration"]) - j.settings.start) * j.settings.fps))
    return jsonify(j.public())


@app.post("/api/jobs/<jid>/start")
def start_job(jid):
    j = job_or_404(jid)
    if j.status not in ("ready", "done", "error", "cancelled"):
        return jsonify(error=f"Cannot start from status '{j.status}'"), 409
    if not j.info:
        PROBE_Q.put(j.id)
        return jsonify(error="Still probing; try again in a moment"), 409
    j.status, j.done = "queued", 0
    RUN_Q.put(j.id)
    return jsonify(j.public())


@app.post("/api/jobs/start_all")
def start_all():
    n = 0
    with LOCK:
        for i in ORDER:
            j = JOBS.get(i)
            if j and j.status == "ready" and j.info:
                j.status, j.done = "queued", 0
                RUN_Q.put(j.id)
                n += 1
    return jsonify(started=n)


@app.post("/api/jobs/<jid>/cancel")
def cancel_job(jid):
    j = job_or_404(jid)
    j.cancel.set()
    if j.status == "queued":
        j.status = "cancelled"
    return jsonify(j.public())


@app.post("/api/jobs/cancel_all")
def cancel_all():
    with LOCK:
        for j in JOBS.values():
            if j.status in ("queued", "rendering", "finishing"):
                j.cancel.set()
                if j.status == "queued":
                    j.status = "cancelled"
    return jsonify(ok=True)


@app.delete("/api/jobs/<jid>")
def remove_job(jid):
    j = job_or_404(jid)
    if j.status in ("rendering", "finishing"):
        j.cancel.set()
    with LOCK:
        JOBS.pop(jid, None)
        if jid in ORDER:
            ORDER.remove(jid)
    return jsonify(ok=True)


@app.post("/api/jobs/clear_finished")
def clear_finished():
    with LOCK:
        for i in list(ORDER):
            if JOBS[i].status == "done":
                ORDER.remove(i)
                JOBS.pop(i, None)
    return jsonify(ok=True)


@app.post("/api/jobs/<jid>/assets")
def add_assets(jid):
    """Save files next to the job's HTML under the exact names it expects."""
    j = job_or_404(jid)
    if j.status in ("rendering", "finishing", "queued"):
        return jsonify(error="Job is busy"), 409
    files, names = request.files.getlist("files"), request.form.getlist("names")
    base = Path(j.path).parent
    for i, f in enumerate(files):
        rel = safe_rel(names[i] if i < len(names) and names[i] else f.filename)
        dest = (base / rel).resolve()
        if base.resolve() not in dest.parents:
            return jsonify(error="Bad file name"), 400
        dest.parent.mkdir(parents=True, exist_ok=True)
        f.save(dest)
    j.rev += 1
    j.status = "probing"
    PROBE_Q.put(j.id)
    return jsonify(j.public())


@app.get("/api/jobs/<jid>/frame")
def frame(jid):
    j = job_or_404(jid)
    if not j.info:
        abort(409)
    t = max(0.0, min(float(request.args.get("t", 0)), j.info["duration"] - 0.001))
    mode = j.settings.mode if j.settings.mode != "auto" else j.info["mode"]
    box = PREVIEW.request(j.path, mode, t, j.rev)
    if "data" not in box:
        return Response(box.get("error", "preview timed out"), status=500)
    return Response(box["data"], mimetype="image/jpeg", headers={"Cache-Control": "no-store"})


@app.get("/api/jobs/<jid>/video")
def video(jid):
    j = job_or_404(jid)
    out = j.result.get("output")
    if not out or not Path(out).exists():
        abort(404)
    return send_file(out, mimetype="video/mp4", conditional=True)


@app.get("/api/jobs/<jid>/download")
def download(jid):
    j = job_or_404(jid)
    out = j.result.get("output")
    if not out or not Path(out).exists():
        abort(404)
    return send_file(out, mimetype="video/mp4", as_attachment=True, download_name=Path(out).name)


@app.post("/api/reveal")
def reveal():
    p = CONFIG["output_dir"]
    Path(p).mkdir(parents=True, exist_ok=True)
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["open", p])
        elif sys.platform.startswith("win"):
            os.startfile(p)  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["xdg-open", p])
    except Exception:
        pass
    return jsonify(path=p)


def main():
    for target in (probe_loop, run_loop):
        threading.Thread(target=target, daemon=True).start()
    PREVIEW.start()
    host, port = os.environ.get("H2M_HOST", "127.0.0.1"), int(os.environ.get("H2M_PORT", 8765))
    print(f"\n  HTML -> MP4 Studio  ->  http://{host}:{port}\n  workspace: {WORK}\n")
    app.run(host=host, port=port, threaded=True, debug=False)


if __name__ == "__main__":
    main()
