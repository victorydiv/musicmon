import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import urlencode

from flask import (Flask, Response, abort, jsonify, make_response, redirect, render_template,
                   request, url_for)

from app import config, converter, discogs, exttags, library, lidarr, navidrome, state, tagger, tasks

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
    library.start_scan()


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


@app.route("/tasks/<task_id>/delete", methods=["POST"])
def delete_task_file(task_id):
    """Permanently delete the file behind a pending or failed task."""
    task = tasks.store.get(task_id)
    if not task or task.status not in _EDITABLE:
        return _message("Can't delete this file",
                        "It's no longer waiting for review (already approved, converting or handled).", status=409)
    try:
        Path(task.source).unlink(missing_ok=True)
    except OSError as exc:
        log.error("Couldn't delete %s: %s", task.source, exc)
        return _message("Couldn't delete the file", f"{task.source}\n\n{exc}", status=500)
    log.info("Deleted by user: %s", task.source)
    tasks.store.update(task_id, status=tasks.DELETED)
    library.refresh_folder(os.path.dirname(task.source))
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
_ACTIVE = (tasks.PENDING, tasks.APPROVED, tasks.PROCESSING, tasks.ERROR)


def _album_tasks(dest_dir: str) -> list:
    return sorted(
        (t for t in tasks.store.all() if t.dest_dir == dest_dir and t.status in _EDITABLE),
        key=lambda t: t.filename.lower(),
    )


def _active_queue_paths() -> set:
    return {os.path.normpath(t.source) for t in tasks.store.all() if t.status in _ACTIVE}


def _inside_library(folder: str) -> bool:
    root = os.path.realpath(config.WATCH_DIR)
    try:
        return os.path.commonpath([os.path.realpath(folder), root]) == root
    except ValueError:  # different drives on Windows
        return False


def _library_home() -> str:
    saved = request.cookies.get("lib_q", "")
    return url_for("library_page") + (f"?{saved}" if saved else "")


@dataclass
class _AlbumSet:
    """The files a Discogs lookup works on: a pending album in the queue, or a
    folder in the library."""
    kind: str        # "queue" | "library"
    key: str         # dest_dir or folder
    name: str
    files: list      # tagger.FileTags; .task_id is the id used in forms
    paths: dict      # id -> path
    args: dict       # query args that identify this set in URLs/forms
    home: str        # where "back" goes when leaving the Discogs pages


def _album_set(params) -> Optional[_AlbumSet]:
    folder = params.get("folder")
    if folder is not None:
        folder = os.path.normpath(folder)
        if not _inside_library(folder):
            return None
        library.refresh_folder(folder)
        files = library.folder_files(folder, _active_queue_paths())
        if not files:
            return None
        return _AlbumSet("library", folder, Path(folder).name or folder, files,
                         {f.task_id: f.path for f in files}, {"folder": folder}, _library_home())

    dest_dir = params.get("dest_dir", "")
    album_tasks = _album_tasks(dest_dir)
    if not album_tasks:
        return None
    files = [tagger.read_tags(t.source, t.id) for t in album_tasks]
    return _AlbumSet("queue", dest_dir, Path(dest_dir).name or dest_dir, files,
                     {t.id: t.source for t in album_tasks}, {"dest_dir": dest_dir}, url_for("index"))


def _safe_back(url: Optional[str]) -> Optional[str]:
    """Only allow 'back' links that stay within the Discogs pages."""
    return url if url and url.startswith("/albums/discogs") else None


def _message(title: str, body: str, back: Optional[str] = None, status: int = 200):
    return render_template("message.html", title=title, body=body,
                           back=back or url_for("index")), status


def _require_discogs():
    if not discogs.enabled():
        abort(404)


def _gone():
    return _message("Album not found",
                    "Those files are no longer available here (already converted, moved, or in the queue).",
                    url_for("index"), 404)


@app.route("/albums/discogs")
def discogs_search():
    _require_discogs()
    aset = _album_set(request.args)
    if not aset:
        return _gone()

    ref = request.args.get("ref", "").strip()
    if ref:
        release_id = discogs.parse_release_ref(ref)
        if release_id:
            return redirect(url_for("discogs_release", release_id=release_id, **aset.args))

    first = aset.files[0]
    artist = request.args.get("artist", first.album_artist or first.artist)
    album = request.args.get("album", first.album or aset.name)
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
        "discogs_search.html", aset=aset, files=aset.files,
        artist=artist, album=album, query=query, fmt=fmt, formats=discogs.FORMATS,
        results=results, error=error, back=request.full_path,
    )


@app.route("/albums/discogs/trackcounts")
def discogs_track_counts():
    _require_discogs()
    ids = [i for i in request.args.getlist("id", type=int) if i][:50]
    try:
        counts, missing = discogs.track_counts(ids)
    except discogs.DiscogsError as exc:
        return jsonify({"error": str(exc)}), 502
    return jsonify({"counts": {str(k): v for k, v in counts.items()}, "missing": missing})


@app.route("/albums/discogs/master/<int:master_id>")
def discogs_master(master_id):
    _require_discogs()
    aset = _album_set(request.args)
    if not aset:
        return _gone()
    fmt = request.args.get("format", "")
    page = request.args.get("page", 1, type=int)
    back = _safe_back(request.args.get("back"))
    master_title, results, error = "", None, None
    try:
        master_title, results = discogs.master_versions(master_id, fmt=fmt, page=page)
    except discogs.DiscogsError as exc:
        error = str(exc)
    return render_template(
        "discogs_versions.html", aset=aset, file_count=len(aset.files),
        master_id=master_id, master_title=master_title, fmt=fmt, formats=discogs.FORMATS,
        results=results, error=error, search_back=back, back=request.full_path,
    )


@app.route("/albums/discogs/release/<int:release_id>")
def discogs_release(release_id):
    _require_discogs()
    aset = _album_set(request.args)
    if not aset:
        return _gone()
    back = _safe_back(request.args.get("back"))
    try:
        info = discogs.get_release(release_id)
    except discogs.DiscogsError as exc:
        return _message("Discogs lookup failed", str(exc), back or aset.home)

    files = aset.files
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
        aset=aset, back=back,
    )


def _rename_files(renames: dict) -> list:
    """Rename {old_path: new_path} within a folder, tolerating swaps between
    the files being renamed. Returns a list of failure messages."""
    failures = []
    moving = {os.path.normcase(os.path.normpath(p)) for p in renames}
    todo = {}
    for old, new in renames.items():
        if os.path.normcase(old) == os.path.normcase(new):
            if old != new:  # case-only change
                todo[old] = new
            continue
        if os.path.exists(new) and os.path.normcase(os.path.normpath(new)) not in moving:
            failures.append(f"{Path(old).name}: {Path(new).name} already exists, not renamed")
            continue
        todo[old] = new
    # Two phases so A->B and B->A don't collide.
    staged = {}
    for i, (old, new) in enumerate(todo.items()):
        tmp = os.path.join(os.path.dirname(old), f".musicmon-rename-{os.getpid()}-{i}{Path(old).suffix}")
        try:
            os.rename(old, tmp)
            staged[tmp] = (old, new)
        except OSError as exc:
            failures.append(f"{Path(old).name}: rename failed ({exc})")
    for tmp, (old, new) in staged.items():
        if new.lower().endswith(".flac"):
            state.mark_ignored(new)  # don't let the watcher queue a renamed FLAC
        try:
            os.rename(tmp, new)
        except OSError as exc:
            os.rename(tmp, old)
            failures.append(f"{Path(old).name}: rename failed ({exc})")
    return failures


@app.route("/albums/discogs/release/<int:release_id>/apply", methods=["POST"])
def discogs_apply(release_id):
    _require_discogs()
    aset_args = {k: request.form[k] for k in ("dest_dir", "folder") if k in request.form}
    preview_url = url_for("discogs_release", release_id=release_id,
                          back=_safe_back(request.form.get("back")), **aset_args)

    if "dest_dir" in aset_args:
        busy = [t for t in tasks.store.all()
                if t.dest_dir == aset_args["dest_dir"] and t.status in (tasks.APPROVED, tasks.PROCESSING)]
        if busy:
            return _message("Album is being converted",
                            "Some tracks in this album are already approved or converting, so their "
                            "tags can't be changed now.", url_for("index"), 409)
    aset = _album_set(request.form)
    if not aset:
        return _gone()

    try:
        info = discogs.get_release(release_id)
    except discogs.DiscogsError as exc:
        return _message("Discogs lookup failed", str(exc), preview_url)

    mapping: dict[str, int] = {}
    for file_id in aset.paths:
        raw = request.form.get(f"map_{file_id}", "")
        if raw == "":
            continue
        try:
            idx = int(raw)
        except ValueError:
            return _message("Invalid track assignment", f"Bad value {raw!r}.", preview_url, 400)
        if not 0 <= idx < len(info.tracks):
            return _message("Invalid track assignment", "Track index out of range.", preview_url, 400)
        mapping[file_id] = idx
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

    by_id = {f.task_id: f for f in aset.files}
    cover = None
    if info.cover_url and any(not by_id[fid].has_picture for fid in mapping):
        cover = discogs.fetch_image(info.cover_url)

    failures, written, open_key, renames = [], 0, None, {}
    for file_id, idx in mapping.items():
        path = aset.paths[file_id]
        track = info.tracks[idx]
        try:
            tagger.write_tags(path, album, track, info.tracks_on_disc(track.disc),
                              info.disc_total, cover)
        except Exception as exc:
            log.exception("Writing tags failed for %s", path)
            failures.append(f"{Path(path).name}: {exc}")
            continue
        written += 1
        src = Path(path)
        new_name = tagger.filename_for(track, info.disc_total, src.suffix)
        log.info("Tagged from Discogs release %s: %s -> %s", release_id, src, track.title)
        if aset.kind == "queue":
            if src.suffix.lower() == ".mp3":  # a loose MP3 waiting to be moved
                new_dest = (library.album_folder_for(str(src.parent), album["album"])
                            if album["album"] else aset.key)
            else:
                new_dest = str(converter.proposed_dest_dir(src, album["album"]))
            tasks.store.update(file_id, dest_dir=new_dest, filename=new_name)
            open_key = open_key or f"pending:{new_dest}"
        elif request.form.get("rename"):
            renames[str(src)] = str(src.with_name(new_name))

    if renames:
        failures += _rename_files(renames)
        lidarr.files_changed(aset.key)
    if aset.kind == "library":
        library.refresh_folder(aset.key)
        library.propose_moves()  # loose MP3s that now have an album tag

    if failures:
        return _message("Some files couldn't be updated",
                        f"{written} file(s) were tagged.\n\n" + "\n".join(failures), aset.home, 500)
    if aset.kind == "queue":
        return redirect(url_for("index", open=open_key))
    sep = "&" if "?" in aset.home else "?"
    return redirect(aset.home + sep + urlencode({"done": aset.key, "n": written}))


# --------------------------------------------------------------------------- Library tab

def _parse_library_args(args) -> tuple:
    criteria = {c for c in args.getlist("c") if c in library.CRITERIA}
    match_all = args.get("mode") == "all"
    text = args.get("text", "").strip()
    show = args.get("show") if args.get("show") in library.SHOW else "problems"
    return criteria, match_all, text, show


def _parse_album_filter(args) -> library.AlbumFilter:
    def number(name: str) -> Optional[int]:
        value = args.get(name, type=int)
        return value if value is not None and value >= 0 else None

    def ordered(low, high):
        return (high, low) if low is not None and high is not None and low > high else (low, high)

    year_from, year_to = ordered(number("year_from"), number("year_to"))
    tracks_min, tracks_max = ordered(number("tracks_min"), number("tracks_max"))
    fmt = args.get("format", "")
    return library.AlbumFilter(year_from, year_to, tracks_min, tracks_max,
                               args.get("genre", "").strip(), fmt if fmt in library.FORMATS else "")


@app.route("/library")
def library_page():
    submitted = "mode" in request.args
    if not submitted and request.cookies.get("lib_q"):
        return redirect(_library_home())  # the tab reopens your last search
    criteria, match_all, text, show = _parse_library_args(request.args)
    limits = _parse_album_filter(request.args)
    sort = request.args.get("sort") if request.args.get("sort") in library.SORTS else "artist"
    descending = request.args.get("dir") == "desc"
    if not submitted:
        criteria = set(library.CRITERIA)  # first visit: everything, "any"
    page = max(1, request.args.get("page", 1, type=int))
    per_page = 50

    st = library.status()
    exclude = _active_queue_paths()
    searchable = bool(criteria) or show != "problems"
    results = library.query(criteria, match_all, text, exclude, show, limits, sort, descending) if searchable else []
    pages = max(1, (len(results) + per_page - 1) // per_page)
    page = min(page, pages)
    shown = results[(page - 1) * per_page: page * per_page]

    done_folder = request.args.get("done")
    filter_args = {"c": sorted(criteria), "mode": "all" if match_all else "any", "text": text, "show": show}
    filter_args.update({name: value for name, value in (
        ("year_from", limits.year_from), ("year_to", limits.year_to),
        ("tracks_min", limits.tracks_min), ("tracks_max", limits.tracks_max),
        ("genre", limits.genre), ("format", limits.fmt),
        ("sort", sort if sort != "artist" or descending else ""), ("dir", "desc" if descending else "")) if value not in (None, "")})
    resp = make_response(render_template(
        "library.html",
        criteria=library.CRITERIA, selected=criteria, match_all=match_all, text=text,
        sorts=library.SORTS, sort=sort, descending=descending, genres=library.genres(),
        limits=limits, formats=library.FORMATS,
        show=show, show_options=library.SHOW, searchable=searchable,
        results=shown, total_albums=len(results),
        total_files=sum(len(r.flagged) for r in results),
        clean_albums=sum(1 for r in results if r.clean),
        page=page, pages=pages, filter_args=filter_args, status=st,
        queued_count=len(exclude), discogs_enabled=discogs.enabled(),
        lidarr_enabled=lidarr.enabled(), tag_names=exttags.SUGGESTIONS,
        done_folder=done_folder,
        done_queued=sum(1 for p in exclude if done_folder and os.path.dirname(p) == done_folder),
        done_count=request.args.get("n", type=int),
    ))
    if submitted:
        resp.set_cookie("lib_q", urlencode(filter_args, doseq=True), samesite="Lax")
    return resp


@app.route("/library/rescan", methods=["POST"])
def library_rescan():
    library.start_scan()
    return redirect(request.referrer or url_for("library_page"))


@app.route("/library/status")
def library_status():
    return jsonify(library.status())


@app.route("/library/cover")
def library_cover():
    folder = os.path.normpath(request.args.get("folder", ""))
    if not _inside_library(folder):
        abort(404)
    path = library.first_with_art(folder)
    data = _cover_for(path) if path else None
    if not data:
        abort(404)
    return Response(data, mimetype="image/jpeg", headers={"Cache-Control": "private, max-age=300"})


@app.route("/library/delete", methods=["POST"])
def library_delete():
    """Permanently delete one or more files of an album in the Library tab."""
    folder = os.path.normpath(request.form.get("folder", ""))
    if not _inside_library(folder):
        abort(404)
    wanted = set(request.form.getlist("id"))
    found = {f.task_id: f.path for f in library.folder_files(folder, _active_queue_paths())
             if f.task_id in wanted}
    if not found:
        return jsonify({"error": "Those files are no longer here, or they're in the Queue tab. Reload the page."}), 409
    deleted, errors = [], []
    for file_id, path in found.items():
        try:
            Path(path).unlink(missing_ok=True)
        except OSError as exc:
            log.error("Couldn't delete %s: %s", path, exc)
            errors.append(f"Couldn't delete {Path(path).name}: {exc}")
            continue
        log.info("Deleted by user: %s", path)
        deleted.append(file_id)
    if len(found) < len(wanted):
        errors.append(f"{len(wanted) - len(found)} file(s) are no longer here, or they're in the Queue tab.")
    library.refresh_folder(folder)
    result = {"deleted": deleted}
    if errors:
        result["error"] = "\n".join(errors)
    return jsonify(result), 200 if deleted else 500


@app.route("/library/tags", methods=["GET", "POST"])
def library_tags():
    """Extended tags of one song (with an id) or of every song in an album."""
    data = request.args if request.method == "GET" else request.get_json(silent=True)
    if data is None or not hasattr(data, "get"):
        abort(400)
    folder, wanted = data.get("folder"), data.get("id")
    if not isinstance(folder, str) or not folder or not _inside_library(folder):
        abort(404)
    library.refresh_folder(folder)
    paths = [f.path for f in library.folder_files(folder, _active_queue_paths())
             if not wanted or f.task_id == wanted]
    if not paths:
        return jsonify({"error": "Those files are no longer here, or they're in the Queue tab. Reload the page."}), 409
    try:
        if request.method == "GET":
            return jsonify(exttags.combined(paths))
        changes = exttags.clean_changes(data.get("changes"))
        written, failures = exttags.apply(paths, changes)
    except exttags.TagError as exc:
        return jsonify({"error": str(exc)}), 400
    log.info("Extended tags changed on %d file(s) in %s: %s", written, folder, ", ".join(changes))
    library.refresh_folder(folder)
    library.propose_moves()  # loose MP3s that now have an album tag
    if failures:
        return jsonify({"error": f"{written} file(s) saved, but these failed: " + "; ".join(failures)}), 500
    return jsonify({"written": written})


@app.route("/library/lidarr", methods=["POST"])
def library_lidarr():
    """Ask Lidarr to look for a better copy of one album."""
    if not lidarr.enabled():
        abort(404)
    folder = os.path.normpath(request.form.get("folder", ""))
    if not _inside_library(folder):
        abort(404)
    library.refresh_folder(folder)
    files = library.low_bitrate_files(folder, _active_queue_paths())
    if not files:
        return jsonify({"error": "No low-bitrate MP3s here any more. Reload the page."}), 409
    try:
        return jsonify(lidarr.search_better(folder, files))
    except lidarr.LidarrError as exc:
        return jsonify({"error": str(exc)}), 502


@app.route("/library/lidarr/<int:command_id>")
def library_lidarr_status(command_id):
    if not lidarr.enabled():
        abort(404)
    try:
        return jsonify(lidarr.command_status(command_id))
    except lidarr.LidarrError as exc:
        return jsonify({"error": str(exc)}), 502


@app.context_processor
def _navidrome_button() -> dict:
    return {"navidrome_enabled": navidrome.enabled()}


@app.route("/navidrome/scan", methods=["GET", "POST"])
def navidrome_scan():
    """POST starts a Navidrome library scan; GET reports on the current one."""
    if not navidrome.enabled():
        abort(404)
    try:
        return jsonify(navidrome.start_scan() if request.method == "POST" else navidrome.scan_status())
    except navidrome.NavidromeError as exc:
        return jsonify({"error": str(exc)}), 502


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
        lidarr.files_changed(os.path.dirname(task.source), task.dest_dir)
        try:
            library.refresh_folder(task.dest_dir)  # new MP3 shows up in the Library tab
            if task.move_only:
                library.refresh_folder(os.path.dirname(task.source))
        except Exception:
            log.exception("Library refresh failed for %s", task.dest_dir)
    else:
        tasks.store.update(task_id, status=tasks.ERROR, error="Failed, see container logs")


def run() -> None:
    log.info("Web UI listening on %s:%d", config.WEB_HOST, config.WEB_PORT)
    app.run(host=config.WEB_HOST, port=config.WEB_PORT, threaded=True, use_reloader=False)
