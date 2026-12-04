import logging
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Optional

from flask import Flask, redirect, render_template, request, url_for

from app import config, converter, tasks

log = logging.getLogger("musicmon.web")

app = Flask(__name__)
_executor: Optional[ThreadPoolExecutor] = None


def init(executor: ThreadPoolExecutor) -> None:
    global _executor
    _executor = executor


def _group_by_album(task_list):
    groups: dict[str, list] = {}
    for t in task_list:
        groups.setdefault(t.dest_dir, []).append(t)
    albums = [
        {
            "dest_dir": dest_dir,
            "album_name": Path(dest_dir).name or dest_dir,
            "tasks": sorted(group_tasks, key=lambda t: t.filename.lower()),
        }
        for dest_dir, group_tasks in groups.items()
    ]
    return sorted(albums, key=lambda a: a["album_name"].lower())


@app.route("/")
def index():
    by_status = {
        "pending": [], "error": [], "approved": [], "processing": [], "done": [], "skipped": [],
    }
    for task in tasks.store.all():
        by_status.setdefault(task.status, []).append(task)
    return render_template(
        "index.html",
        pending_albums=_group_by_album(by_status["pending"]),
        error_albums=_group_by_album(by_status["error"]),
        queued=by_status["approved"],
        processing=by_status["processing"],
        done=by_status["done"],
        skipped=by_status["skipped"],
        watch_dir=config.WATCH_DIR,
    )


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
