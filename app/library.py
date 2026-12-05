"""In-memory index of the music library's tags, for the Library tab.

A background scan walks WATCH_DIR and reads tags with mutagen, re-reading only
files whose size/mtime changed since the last scan. Filtering then runs on the
index, so it's instant. The index is saved to SQLite (app.db), so after a
restart only new or changed files are read again.
"""
import hashlib
import logging
import os
import threading
import time
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional

from app import config, db, tagger

log = logging.getLogger("musicmon.library")

CRITERIA = {
    "art": "Missing album art",
    "filename": "Filename doesn't match title",
    "title": "Missing title",
    "artist": "Missing artist",
    "album": "Missing album",
    "track": "Missing track number",
    "year": "Missing year",
}


def file_id(path: str) -> str:
    return hashlib.sha1(path.encode("utf-8", "surrogateescape")).hexdigest()[:16]


def issues_for(t: tagger.FileTags) -> set:
    found = set()
    if not t.has_picture:
        found.add("art")
    if not t.title:
        found.add("title")
    elif not tagger.filename_matches_title(t.filename, t.title):
        found.add("filename")
    if not t.artist:
        found.add("artist")
    if not t.album:
        found.add("album")
    if t.track is None:
        found.add("track")
    if not t.year:
        found.add("year")
    return found


@dataclass
class Entry:
    tags: tagger.FileTags
    stamp: tuple  # (mtime, size) the tags were read at
    issues: set = field(default_factory=set)


_index: dict[str, Entry] = {}
_lock = threading.Lock()
_scan_lock = threading.Lock()
_status = {"scanning": False, "files": 0, "read": 0, "started": None, "finished": None, "error": None}
_loaded = False
_SAVE_EVERY = 200


def _stamp(path: str) -> Optional[tuple]:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_mtime, st.st_size)


def _read(path: str, stamp: tuple) -> Entry:
    tags = tagger.read_tags(path, file_id(path))
    return Entry(tags=tags, stamp=stamp, issues=issues_for(tags))


def _load() -> None:
    """Fill the index from the database (once, at the start of the first scan)."""
    global _loaded
    if _loaded:
        return
    _loaded = True
    entries = {}
    for path, stamp, data in db.load_library():
        try:
            tags = tagger.FileTags(**{**data, "task_id": file_id(path), "path": path})
        except TypeError:
            continue
        entries[path] = Entry(tags=tags, stamp=tuple(stamp), issues=issues_for(tags))
    with _lock:
        for path, entry in entries.items():
            _index.setdefault(path, entry)
    if entries:
        log.info("Loaded %d library files from the database", len(entries))


def _row(path: str, entry: Entry) -> tuple:
    return (path, entry.stamp, asdict(entry.tags))


def _walk(root: str):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        for name in filenames:
            if name.lower().endswith(tagger.AUDIO_EXTS):
                yield os.path.join(dirpath, name)


def scan() -> None:
    """Full (incremental) scan of WATCH_DIR. Safe to call repeatedly."""
    if not _scan_lock.acquire(blocking=False):
        return  # one already running
    try:
        _status.update(scanning=True, files=0, read=0, started=time.time(), error=None)
        _load()
        seen = set()
        pending = []
        for path in _walk(config.WATCH_DIR):
            seen.add(path)
            _status["files"] += 1
            stamp = _stamp(path)
            if stamp is None:
                continue
            with _lock:
                current = _index.get(path)
            if current and current.stamp == stamp:
                continue
            entry = _read(path, stamp)
            _status["read"] += 1
            with _lock:
                _index[path] = entry
            pending.append(_row(path, entry))
            if len(pending) >= _SAVE_EVERY:
                db.save_library(pending)
                pending = []
        with _lock:
            gone = list(set(_index) - seen)
            for path in gone:
                del _index[path]
        db.save_library(pending, gone)
        log.info("Library scan done: %d files (%d read)", _status["files"], _status["read"])
    except Exception as exc:
        log.exception("Library scan failed")
        _status["error"] = str(exc)
    finally:
        _status.update(scanning=False, finished=time.time())
        _scan_lock.release()


def start_scan() -> None:
    threading.Thread(target=scan, name="library-scan", daemon=True).start()


def status() -> dict:
    with _lock:
        indexed = len(_index)
    return {**_status, "indexed": indexed}


def refresh_folder(folder: str) -> None:
    """Re-read one folder now (after tagging/renaming or a finished conversion)."""
    folder = os.path.normpath(folder)
    try:
        names = os.listdir(folder)
    except OSError:
        names = []
    present = {os.path.join(folder, n) for n in names if n.lower().endswith(tagger.AUDIO_EXTS)}
    with _lock:
        gone = [p for p in _index if os.path.dirname(p) == folder and p not in present]
        for path in gone:
            del _index[path]
    changed = []
    for path in present:
        stamp = _stamp(path)
        if stamp is None:
            continue
        with _lock:
            current = _index.get(path)
        if current and current.stamp == stamp:
            continue
        entry = _read(path, stamp)
        with _lock:
            _index[path] = entry
        changed.append(_row(path, entry))
    db.save_library(changed, gone)


def folder_files(folder: str, exclude: set) -> list:
    """Tags for every audio file directly in `folder`, minus excluded paths."""
    folder = os.path.normpath(folder)
    with _lock:
        entries = [e for p, e in _index.items() if os.path.dirname(p) == folder and p not in exclude]
    return sorted((e.tags for e in entries), key=lambda t: t.filename.lower())


SHOW = {
    "problems": "with these problems",
    "clean": "without any of these problems",
    "all": "all albums",
}


@dataclass
class AlbumResult:
    folder: str
    name: str
    album: str
    artist: str
    total: int
    flagged: list           # [(FileTags, issues)] files with the checked problems
    counts: dict            # criterion -> number of flagged files with it
    has_art: bool           # any file in the folder has art (for the thumbnail)
    files: list = field(default_factory=list)  # [(FileTags, issues)] every file, for clean albums

    @property
    def clean(self) -> bool:
        return not self.flagged

    @property
    def rows(self) -> list:
        """Files to list when the album is expanded."""
        return self.flagged or self.files


def query(criteria: set, match_all: bool, text: str, exclude: set, show: str = "problems") -> list:
    """Albums (folders) matching the search.

    show="problems": folders with at least one file meeting the criteria (any
    or all of them, per `match_all`). show="clean": folders where no file has
    any of the checked problems. show="all": every folder."""
    text = (text or "").strip().lower()
    with _lock:
        entries = [(p, e) for p, e in _index.items() if p not in exclude]
    by_folder: dict[str, list] = {}
    for path, entry in entries:
        by_folder.setdefault(os.path.dirname(path), []).append(entry)

    results = []
    for folder, folder_entries in by_folder.items():
        if text:
            haystack = folder.lower() + " " + " ".join(
                f"{e.tags.album} {e.tags.artist} {e.tags.album_artist}".lower() for e in folder_entries)
            if text not in haystack:
                continue
        flagged = []
        for e in folder_entries:
            hits = e.issues & criteria
            if criteria and ((match_all and hits == criteria) or (not match_all and hits)):
                flagged.append((e.tags, hits))
        if show == "problems" and not flagged:
            continue
        if show == "clean" and any(e.issues & criteria for e in folder_entries):
            continue
        flagged.sort(key=lambda fi: fi[0].filename.lower())
        files = sorted(((e.tags, e.issues & criteria) for e in folder_entries),
                       key=lambda fi: fi[0].filename.lower())
        albums = Counter(e.tags.album for e in folder_entries if e.tags.album)
        artists = Counter((e.tags.album_artist or e.tags.artist) for e in folder_entries
                          if e.tags.album_artist or e.tags.artist)
        counts = Counter(c for _, hits in flagged for c in hits)
        results.append(AlbumResult(
            folder=folder,
            name=Path(folder).name or folder,
            album=albums.most_common(1)[0][0] if albums else "",
            artist=artists.most_common(1)[0][0] if artists else "",
            total=len(folder_entries),
            flagged=flagged,
            counts={c: counts[c] for c in CRITERIA if counts.get(c)},
            has_art=any(e.tags.has_picture for e in folder_entries),
            files=files,
        ))
    results.sort(key=lambda r: (r.artist.lower(), r.album.lower() or r.name.lower(), r.folder.lower()))
    return results


def first_with_art(folder: str) -> Optional[str]:
    folder = os.path.normpath(folder)
    with _lock:
        paths = sorted(p for p, e in _index.items() if os.path.dirname(p) == folder and e.tags.has_picture)
    return paths[0] if paths else None
