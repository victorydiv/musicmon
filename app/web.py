import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Optional

from flask import Flask, Response, abort, redirect, render_template, request, url_for

from app import config, converter, discogs, tagger, tasks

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
        discogs_enabled=discogs.enabled(),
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


# --------------------------------------------------------------------------- Discogs

_EDITABLE = (tasks.PENDING, tasks.ERROR)


def _album_tasks(dest_dir: str) -> list:
    return sorted(
        (t for t in tasks.store.all() if t.dest_dir == dest_dir and t.status in _EDITABLE),
        key=lambda t: t.filename.lower(),
    )


def _safe_back(url: Optional[str]) -> Optional[str]:
    """Only allow 'back' links that stay within the Discogs pages."""
    return url if url and url.startswith("/albums/discogs") else None


def _message(title: str, body: str, back: Optional[str] = None, status: int = 200):
    return render_template("message.html", title=title, body=body,
                           back=back or url_for("index")), status


def _require_discogs():
    if not discogs.enabled():
        abort(404)


@app.route("/albums/discogs")
def discogs_search():
    _require_discogs()
    dest_dir = request.args.get("dest_dir", "")
    album_tasks = _album_tasks(dest_dir)
    if not album_tasks:
        return redirect(url_for("index"))

    ref = request.args.get("ref", "").strip()
    if ref:
        release_id = discogs.parse_release_ref(ref)
        if release_id:
            return redirect(url_for("discogs_release", release_id=release_id, dest_dir=dest_dir))

    files = [tagger.read_tags(t.source, t.id) for t in album_tasks]
    first = files[0]
    artist = request.args.get("artist", first.album_artist or first.artist)
    album = request.args.get("album", first.album or Path(dest_dir).name)
    query = request.args.get("q", "").strip()
    fmt = request.args.get("format", "")
    page = request.args.get("page", 1, type=int)

    results, error = None, None
    if ref:
        error = "That doesn't look like a Discogs release URL or ID."
    elif query or artist or album:
        try:
            results = discogs.search(artist=artist, album=album, query=query, fmt=fmt, page=page)
        except discogs.DiscogsError as exc:
            error = str(exc)

    return render_template(
        "discogs_search.html",
        dest_dir=dest_dir, album_name=Path(dest_dir).name or dest_dir, files=files,
        artist=artist, album=album, query=query, fmt=fmt, formats=discogs.FORMATS,
        results=results, error=error, back=request.full_path,
    )


@app.route("/albums/discogs/master/<int:master_id>")
def discogs_master(master_id):
    _require_discogs()
    dest_dir = request.args.get("dest_dir", "")
    album_tasks = _album_tasks(dest_dir)
    if not album_tasks:
        return redirect(url_for("index"))
    fmt = request.args.get("format", "")
    page = request.args.get("page", 1, type=int)
    back = _safe_back(request.args.get("back"))
    master_title, results, error = "", None, None
    try:
        master_title, results = discogs.master_versions(master_id, fmt=fmt, page=page)
    except discogs.DiscogsError as exc:
        error = str(exc)
    return render_template(
        "discogs_versions.html",
        dest_dir=dest_dir, album_name=Path(dest_dir).name or dest_dir, file_count=len(album_tasks),
        master_id=master_id, master_title=master_title, fmt=fmt, formats=discogs.FORMATS,
        results=results, error=error, search_back=back, back=request.full_path,
    )


@app.route("/albums/discogs/release/<int:release_id>")
def discogs_release(release_id):
    _require_discogs()
    dest_dir = request.args.get("dest_dir", "")
    album_tasks = _album_tasks(dest_dir)
    if not album_tasks:
        return redirect(url_for("index"))
    back = _safe_back(request.args.get("back"))
    try:
        info = discogs.get_release(release_id)
    except discogs.DiscogsError as exc:
        return _message("Discogs lookup failed", str(exc), back)

    files = [tagger.read_tags(t.source, t.id) for t in album_tasks]
    matches = tagger.all_matches(files, info.tracks)
    data = {
        "tracks": [
            {"index": t.index, "position": t.position, "disc": t.disc, "number": t.number,
             "title": t.title, "artist": t.artist, "duration": t.duration,
             "durationText": t.duration_text}
            for t in info.tracks
        ],
        "files": [
            {"id": f.task_id, "filename": f.filename, "title": f.title, "track": f.track,
             "disc": f.disc, "duration": f.duration,
             "durationText": discogs.format_duration(f.duration)}
            for f in files
        ],
        "matches": matches,
        "discTotal": info.disc_total,
    }
    return render_template(
        "discogs_preview.html",
        info=info, files=files, data=data, strategies=tagger.STRATEGIES,
        missing_art=sum(1 for f in files if not f.has_picture),
        dest_dir=dest_dir, album_name=Path(dest_dir).name or dest_dir, back=back,
    )


@app.route("/albums/discogs/release/<int:release_id>/apply", methods=["POST"])
def discogs_apply(release_id):
    _require_discogs()
    dest_dir = request.form.get("dest_dir", "")
    preview_url = url_for("discogs_release", release_id=release_id, dest_dir=dest_dir,
                          back=_safe_back(request.form.get("back")))

    busy = [t for t in tasks.store.all()
            if t.dest_dir == dest_dir and t.status in (tasks.APPROVED, tasks.PROCESSING)]
    if busy:
        return _message("Album is being converted",
                        "Some tracks in this album are already approved or converting, so their "
                        "tags can't be changed now.", url_for("index"), 409)
    album_tasks = {t.id: t for t in _album_tasks(dest_dir)}
    if not album_tasks:
        return redirect(url_for("index"))

    try:
        info = discogs.get_release(release_id)
    except discogs.DiscogsError as exc:
        return _message("Discogs lookup failed", str(exc), preview_url)

    mapping: dict[str, int] = {}
    for task_id in album_tasks:
        raw = request.form.get(f"map_{task_id}", "")
        if raw == "":
            continue
        try:
            idx = int(raw)
        except ValueError:
            return _message("Invalid track assignment", f"Bad value {raw!r}.", preview_url, 400)
        if not 0 <= idx < len(info.tracks):
            return _message("Invalid track assignment", "Track index out of range.", preview_url, 400)
        mapping[task_id] = idx
    if len(set(mapping.values())) != len(mapping):
        return _message("Duplicate track assignment",
                        "Two files were assigned to the same Discogs track.", preview_url, 400)
    if not mapping:
        return _message("Nothing to write", "No files were assigned to a Discogs track.", preview_url, 400)

    album = {
        "album": request.form.get("album", info.title).strip(),
        "album_artist": request.form.get("album_artist", info.album_artist).strip(),
        "year": request.form.get("year", info.year).strip(),
        "genre": request.form.get("genre", info.genre).strip(),
        "label": request.form.get("label", info.label).strip(),
        "catno": request.form.get("catno", info.catno).strip(),
        "release_id": info.release_id,
    }

    files = {tid: tagger.read_tags(album_tasks[tid].source, tid) for tid in mapping}
    cover = None
    if info.cover_url and any(not f.has_picture for f in files.values()):
        cover = discogs.fetch_image(info.cover_url)

    failures, open_key = [], None
    for task_id, idx in mapping.items():
        task = album_tasks[task_id]
        track = info.tracks[idx]
        try:
            tagger.write_tags(task.source, album, track, info.tracks_on_disc(track.disc),
                              info.disc_total, cover)
        except Exception as exc:
            log.exception("Writing tags failed for %s", task.source)
            failures.append(f"{Path(task.source).name}: {exc}")
            continue
        src = Path(task.source)
        new_dest = str(converter.proposed_dest_dir(src, album["album"]))
        tasks.store.update(task_id, dest_dir=new_dest,
                           filename=tagger.filename_for(track, info.disc_total, src.suffix))
        open_key = open_key or f"pending:{new_dest}"
        log.info("Tagged from Discogs release %s: %s -> %s", release_id, src, track.title)

    if failures:
        return _message("Some files couldn't be tagged",
                        "The other files were updated.\n\n" + "\n".join(failures),
                        url_for("index"), 500)
    return redirect(url_for("index", open=open_key))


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
