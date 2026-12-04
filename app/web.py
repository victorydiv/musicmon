import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Optional

from flask import Flask, Response, abort, redirect, render_template, request, url_for

from app import config, converter, tasks

log = logging.getLogger("musicmon.web")

app = Flask(__name__)
_executor: Optional[ThreadPoolExecutor] = None

# source path -> (mtime, jpeg bytes or None). Lost on restart, which is fine.
_cover_cache: dict[str, tuple[float, Optional[bytes]]] = {}
_cover_lock = threading.Lock()

# Background embedded-art checks, so page loads never wait on ffprobe.
_art_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="art-check")
_art_inflight: set[str] = set()
_art_lock = threading.Lock()


def init(executor: ThreadPoolExecutor) -> None:
    global _executor
    _executor = executor


def _check_art(task_id: str, mtime: float) -> None:
    try:
        task = tasks.store.get(task_id)
        if task:
            has_art = converter.has_embedded_art(Path(task.source))
            tasks.store.update(task_id, has_art=has_art, art_mtime=mtime)
    except Exception:
        log.exception("Album art check failed for task %s", task_id)
    finally:
        with _art_lock:
            _art_inflight.discard(task_id)


def _refresh_art(task_list) -> None:
    """Queue an art check for any task whose file changed since it was last checked."""
    for t in task_list:
        try:
            mtime = Path(t.source).stat().st_mtime
        except OSError:
            continue
        if t.art_mtime == mtime:
            continue
        with _art_lock:
            if t.id in _art_inflight:
                continue
            _art_inflight.add(t.id)
        _art_executor.submit(_check_art, t.id, mtime)


def _art_summary(group_tasks) -> dict:
    total = len(group_tasks)
    with_art = sum(1 for t in group_tasks if t.has_art)
    unknown = sum(1 for t in group_tasks if t.has_art is None)
    if unknown:
        state = "checking"
    elif with_art == total:
        state = "ok"
    elif with_art == 0:
        state = "none"
    else:
        state = "partial"
    return {
        "state": state,
        "with_art": with_art,
        "missing": total - with_art - unknown,
        "total": total,
        # Cache-buster so the thumbnail reloads after tags are fixed.
        "version": int(max((t.art_mtime or 0) for t in group_tasks)),
    }


def _group_by_album(task_list, with_art: bool = False):
    groups: dict[str, list] = {}
    for t in task_list:
        groups.setdefault(t.dest_dir, []).append(t)
    albums = []
    for dest_dir, group_tasks in groups.items():
        album = {
            "dest_dir": dest_dir,
            "album_name": Path(dest_dir).name or dest_dir,
            "tasks": sorted(group_tasks, key=lambda t: t.filename.lower()),
        }
        if with_art:
            album["art"] = _art_summary(group_tasks)
            if album["art"]["state"] in ("none", "partial"):
                # Hint for fixing tags: an image you could embed. Tracks may
                # still be sitting in their original (pre-move) folders.
                for folder in {Path(t.source).parent for t in group_tasks}:
                    found = converter.find_folder_cover(folder)
                    if found:
                        album["folder_cover"] = found.name
                        break
        albums.append(album)
    return sorted(albums, key=lambda a: a["album_name"].lower())


@app.route("/")
def index():
    by_status = {
        "pending": [], "error": [], "approved": [], "processing": [], "done": [], "skipped": [],
    }
    for task in tasks.store.all():
        by_status.setdefault(task.status, []).append(task)
    _refresh_art(by_status["pending"])
    return render_template(
        "index.html",
        pending_albums=_group_by_album(by_status["pending"], with_art=True),
        error_albums=_group_by_album(by_status["error"]),
        queued=by_status["approved"],
        processing=by_status["processing"],
        done=by_status["done"],
        skipped=by_status["skipped"],
        watch_dir=config.WATCH_DIR,
    )


def _cover_for(source: str) -> Optional[bytes]:
    try:
        mtime = Path(source).stat().st_mtime
    except OSError:
        return None
    with _cover_lock:
        cached = _cover_cache.get(source)
    if cached and cached[0] == mtime:
        return cached[1]
    data = converter.extract_cover_thumbnail(Path(source))
    with _cover_lock:
        _cover_cache[source] = (mtime, data)
    return data


@app.route("/albums/cover")
def album_cover():
    """Thumbnail of the art embedded in the album's tracks (first one that has it)."""
    dest_dir = request.args.get("dest_dir", "")
    candidates = [
        t for t in tasks.store.all()
        if t.dest_dir == dest_dir and t.status in (tasks.PENDING, tasks.ERROR) and t.has_art
    ]
    for t in sorted(candidates, key=lambda t: t.filename.lower())[:5]:
        data = _cover_for(t.source)
        if data:
            return Response(data, mimetype="image/jpeg",
                            headers={"Cache-Control": "private, max-age=300"})
    abort(404)


@app.route("/tasks/<task_id>/approve", methods=["POST"])
def approve(task_id):
    dest_dir = request.form.get("dest_dir", "").strip()
    filename = request.form.get("filename", "").strip()
    task = tasks.store.update(
        task_id, dest_dir=dest_dir, filename=filename, status=tasks.APPROVED, error=None
    )
    if task and _executor:
        _executor.submit(_run_task, task_id)
    return redirect(url_for("index"))


@app.route("/tasks/<task_id>/skip", methods=["POST"])
def skip(task_id):
    tasks.store.update(task_id, status=tasks.SKIPPED)
    return redirect(url_for("index"))


@app.route("/albums/approve", methods=["POST"])
def approve_album():
    dest_dir = request.form.get("dest_dir", "")
    for task in tasks.store.all():
        if task.dest_dir == dest_dir and task.status in (tasks.PENDING, tasks.ERROR):
            tasks.store.update(task.id, status=tasks.APPROVED, error=None)
            if _executor:
                _executor.submit(_run_task, task.id)
    return redirect(url_for("index"))


def _run_task(task_id: str) -> None:
    task = tasks.store.get(task_id)
    if not task:
        return
    tasks.store.update(task_id, status=tasks.PROCESSING)
    try:
        ok = converter.execute_task(task)
    except Exception as exc:
        log.exception("Task %s failed", task_id)
        tasks.store.update(task_id, status=tasks.ERROR, error=str(exc))
        return
    if ok:
        tasks.store.update(task_id, status=tasks.DONE, error=None)
    else:
        tasks.store.update(task_id, status=tasks.ERROR, error="Failed, see container logs")


def run() -> None:
    log.info("Web UI listening on %s:%d", config.WEB_HOST, config.WEB_PORT)
    app.run(host=config.WEB_HOST, port=config.WEB_PORT, threaded=True, use_reloader=False)
