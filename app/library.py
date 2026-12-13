"""In-memory index of the music library's tags, for the Library tab.

A background scan walks WATCH_DIR and reads tags with mutagen, re-reading only
files whose size/mtime changed since the last scan. Filtering then runs on the
index, so it's instant. The index is saved to SQLite (app.db), so after a
restart only new or changed files are read again.
"""
import hashlib
import logging
import os
import re
import threading
import time
from collections import Counter
from dataclasses import asdict, dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from typing import Optional

from app import config, converter, db, tagger, tasks

log = logging.getLogger("musicmon.library")

CRITERIA = {
    "art": "Missing album art",
    "filename": "Filename doesn't match title",
    "title": "Missing title",
    "artist": "Missing artist",
    "album": "Missing album",
    "track": "Missing track number",
    "year": "Missing year",
    "loose": "Loose in artist folder",
    "incomplete": "Missing tracks",
    "bitrate": f"MP3 bitrate below {config.MIN_BITRATE}k",
}


def file_id(path: str) -> str:
    return hashlib.sha1(path.encode("utf-8", "surrogateescape")).hexdigest()[:16]


def issues_for(t: tagger.FileTags) -> set:
    """Problems visible from the file alone ("loose" and "incomplete" depend
    on its folder, see loose_files and missing_tracks)."""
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
    # 2% slack: a file's measured bitrate can land just under its nominal one.
    if t.bitrate and t.path.lower().endswith(".mp3") and t.bitrate < config.MIN_BITRATE * 0.98:
        found.add("bitrate")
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


def _is_hidden(folder_name: str) -> bool:
    """True for system folders like ".Trash-1000" or ".stfolder", but not for
    music that starts with a dot: "...But Seriously", ".38 Special"."""
    return re.match(r"\.[^.\d\s]", folder_name) is not None


def _walk(root: str):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not _is_hidden(d)]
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
        propose_moves()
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


# --------------------------------------------------------------------------- loose MP3s

@lru_cache(maxsize=65536)
def _name_key(name: str) -> str:
    return tagger._norm(name.replace("_", " ")).removeprefix("the ")


def _is_artist_folder(folder: str, tags: list, has_subfolders: bool) -> bool:
    """True if `folder` is an artist's folder rather than an album's, judging
    by the tags of the files directly in it."""
    root = os.path.normpath(config.WATCH_DIR)
    if folder == root:
        return False
    parent = os.path.dirname(folder)
    name = _name_key(os.path.basename(folder))
    if not name:
        return False
    albums = [_name_key(t.album) for t in tags if t.album]

    if any(name in (_name_key(t.artist), _name_key(t.album_artist)) for t in tags):
        if parent == root:
            return True
        # Deeper down, Artist/Artist is a self-titled album's folder.
        return _name_key(os.path.basename(parent)) != name and albums.count(name) * 2 <= len(tags)

    # The name doesn't match the tags ("Various Artists", a spelling variant),
    # but a top-level folder that holds album folders is an artist folder,
    # unless it's named after the album itself (with CD1/CD2 inside).
    return parent == root and has_subfolders and not any(a and a in name for a in albums)


def loose_files() -> dict:
    """{path: FileTags} of MP3s sitting directly in an artist folder."""
    if not config.ORGANIZE_BY_ALBUM:
        return {}
    by_folder: dict[str, list] = {}
    with _lock:
        for path, entry in _index.items():
            by_folder.setdefault(os.path.normpath(os.path.dirname(path)), []).append((path, entry.tags))
    parents = {os.path.dirname(folder) for folder in by_folder}
    loose = {}
    for folder, files in by_folder.items():
        if _is_artist_folder(folder, [t for _, t in files], folder in parents):
            loose.update((p, t) for p, t in files if p.lower().endswith(".mp3"))
    return loose


def album_folder_for(artist_folder: str, album: str) -> str:
    """Where `album` belongs under `artist_folder`: the subfolder that already
    holds that album (whatever it's called), else one named after it."""
    artist_folder = os.path.normpath(artist_folder)
    want = album.strip().lower()
    with _lock:
        holding = Counter(
            os.path.dirname(p) for p, e in _index.items()
            if e.tags.album.strip().lower() == want
            and os.path.dirname(os.path.dirname(p)) == artist_folder)
    if holding:
        return min(holding, key=lambda f: (-holding[f], f))
    name = converter.sanitize_folder_name(album)
    try:
        for existing in sorted(os.listdir(artist_folder)):
            if existing.lower() == name.lower() and os.path.isdir(os.path.join(artist_folder, existing)):
                name = existing
                break
    except OSError:
        pass
    return os.path.join(artist_folder, name)


def propose_moves() -> int:
    """Queue loose MP3s for review, to be moved into their album's folder.
    Nothing moves until it's approved. Files without an album tag can't be
    placed; they stay in the Library tab, flagged as loose. Files already
    queued or skipped aren't proposed again."""
    known = {t.source for t in tasks.store.all() if t.status not in (tasks.DONE, tasks.DELETED)}
    dests: dict[tuple, str] = {}
    count = 0
    for path, tags in sorted(loose_files().items()):
        if path in known or not tags.album or not os.path.exists(path):
            continue
        key = (os.path.dirname(path), tags.album)
        if key not in dests:
            dests[key] = album_folder_for(*key)
        tasks.store.add(source=path, dest_dir=dests[key], filename=tags.filename)
        count += 1
    if count:
        log.info("Queued %d loose MP3(s) for review", count)
    return count


# --------------------------------------------------------------------------- search

SHOW = {
    "problems": "with these problems",
    "clean": "without any of these problems",
    "all": "all albums",
}


FORMATS = {"": "Any format", "mp3": "MP3", "flac": "FLAC"}


@dataclass
class AlbumFilter:
    """Limits on the album as a whole. None (or "") means no limit."""
    year_from: Optional[int] = None
    year_to: Optional[int] = None
    tracks_min: Optional[int] = None
    tracks_max: Optional[int] = None
    genre: str = ""  # albums with a file whose genre contains this text
    fmt: str = ""  # albums with at least one file of this type

    def accepts(self, entries: list) -> bool:
        if self.fmt and not any(e.tags.path.lower().endswith("." + self.fmt) for e in entries):
            return False
        if self.genre and not any(self.genre.lower() in e.tags.genre.lower() for e in entries):
            return False
        if not _in_range(len(entries), self.tracks_min, self.tracks_max):
            return False
        if self.year_from is None and self.year_to is None:
            return True
        year = _album_year(entries)
        return year.isdigit() and _in_range(int(year), self.year_from, self.year_to)


def _in_range(value: int, low: Optional[int], high: Optional[int]) -> bool:
    return (low is None or value >= low) and (high is None or value <= high)


def _album_year(entries: list) -> str:
    """The year most of the album's files have, or "" if none have one."""
    years = Counter(e.tags.year for e in entries if e.tags.year)
    return years.most_common(1)[0][0] if years else ""


def missing_tracks(tags: list) -> str:
    """Track numbers missing from an album folder, like "4, 7-9" ("" if none).

    Goes by gaps in the numbering and the track total in the tags ("3/12").
    Says nothing when it can't be sure: files without a track number, folders
    mixing several albums, or numbers like 101 that include the disc."""
    if not tags or any(not t.track or t.track >= 100 for t in tags):
        return ""
    albums = Counter(_name_key(t.album) for t in tags)
    if albums.most_common(1)[0][1] * 2 <= len(tags) and len(tags) > 1:
        return ""

    discs: dict[int, list] = {}
    for t in tags:
        discs.setdefault(t.disc or 1, []).append(t)
    totals = {t.track_total for t in tags}
    numbers = [t.track for t in tags]
    if len(discs) > 1 and len(set(numbers)) == len(numbers):
        discs = {1: tags}  # numbered straight through all the discs
    elif len(discs) > 1 and totals == {len(tags)}:
        # The total counts the whole set, so it's no use for a single disc.
        totals = set()

    parts = []
    for disc, files in sorted(discs.items()):
        have = {t.track for t in files}
        # A later disc on its own may carry on from the previous one's numbers.
        first = min(have) if disc > 1 and len(discs) == 1 else 1
        last = max(have)
        if totals:
            last = max(last, *(t.track_total or 0 for t in files))
        gaps = [n for n in range(first, min(last, 99) + 1) if n not in have]
        if gaps:
            parts.append((f"disc {disc}: " if len(discs) > 1 else "") + _ranges(gaps))
    return "; ".join(parts)


def _ranges(numbers: list) -> str:
    runs: list = []
    for n in numbers:
        if runs and n == runs[-1][1] + 1:
            runs[-1][1] = n
        else:
            runs.append([n, n])
    return ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in runs)


def genres() -> list:
    """Every genre in the library, most common first."""
    with _lock:
        found = Counter(g for e in _index.values() for g in e.tags.genre.split("; ") if g)
    return [g for g, _ in found.most_common()]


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
    year: str = ""
    genre: str = ""
    bitrate: Optional[int] = None  # average kbps
    missing: str = ""       # missing track numbers, if that problem is checked
    low_bitrate: int = 0    # MP3s below MIN_BITRATE, whatever problems are checked
    files: list = field(default_factory=list)  # [(FileTags, issues)] every file, for clean albums

    @property
    def clean(self) -> bool:
        return not self.flagged and not self.missing

    @property
    def rows(self) -> list:
        """Files to list when the album is expanded."""
        return self.flagged or self.files


SORTS = {
    "artist": "Artist", "album": "Album", "year": "Year", "genre": "Genre",
    "tracks": "Tracks", "bitrate": "Bitrate", "problems": "Problem files", "folder": "Folder",
}
_SORT_VALUES = {
    "artist": lambda r: r.artist.lower(),
    "album": lambda r: r.album.lower() or r.name.lower(),
    "year": lambda r: r.year,
    "genre": lambda r: r.genre.lower(),
    "tracks": lambda r: r.total,
    "bitrate": lambda r: r.bitrate,
    "problems": lambda r: len(r.flagged),
    "folder": lambda r: r.folder.lower(),
}


def query(criteria: set, match_all: bool, text: str, exclude: set, show: str = "problems",
          limits: Optional[AlbumFilter] = None, sort: str = "artist", descending: bool = False) -> list:
    """Albums (folders) matching the search.

    show="problems": folders with at least one file meeting the criteria (any
    or all of them, per `match_all`). show="clean": folders where no file has
    any of the checked problems. show="all": every folder.
    `limits` narrows any of these by year, track count, genre or format.
    "incomplete" is a problem of the album, not of any one file."""
    text = (text or "").strip().lower()
    loose = loose_files() if "loose" in criteria else {}
    check_tracks = "incomplete" in criteria
    criteria = criteria - {"incomplete"}
    with _lock:
        everything = list(_index.items())
    entries = [(p, e) for p, e in everything if p not in exclude]
    # Tracks still in the queue aren't missing, so they count here.
    all_tags: dict[str, list] = {}
    if check_tracks:
        for path, entry in everything:
            all_tags.setdefault(os.path.dirname(path), []).append(entry.tags)
    by_folder: dict[str, list] = {}
    for path, entry in entries:
        if path in loose:
            entry = replace(entry, issues=entry.issues | {"loose"})
        by_folder.setdefault(os.path.dirname(path), []).append(entry)

    results = []
    for folder, folder_entries in by_folder.items():
        if limits and not limits.accepts(folder_entries):
            continue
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
        missing = missing_tracks(all_tags[folder]) if check_tracks else ""
        if match_all and check_tracks:
            if not missing:
                flagged = []
            elif criteria and not flagged:
                missing = "" if show != "clean" else missing
        if show == "problems" and not flagged and not missing:
            continue
        if show == "clean" and (missing or any(e.issues & criteria for e in folder_entries)):
            continue
        flagged.sort(key=lambda fi: fi[0].filename.lower())
        files = sorted(((e.tags, e.issues & criteria) for e in folder_entries),
                       key=lambda fi: fi[0].filename.lower())
        albums = Counter(e.tags.album for e in folder_entries if e.tags.album)
        artists = Counter((e.tags.album_artist or e.tags.artist) for e in folder_entries
                          if e.tags.album_artist or e.tags.artist)
        counts = Counter(c for _, hits in flagged for c in hits)
        genre = Counter(e.tags.genre for e in folder_entries if e.tags.genre)
        rates = [e.tags.bitrate for e in folder_entries if e.tags.bitrate]
        results.append(AlbumResult(
            folder=folder,
            name=Path(folder).name or folder,
            album=albums.most_common(1)[0][0] if albums else "",
            artist=artists.most_common(1)[0][0] if artists else "",
            total=len(folder_entries),
            flagged=flagged,
            counts={c: counts[c] for c in CRITERIA if counts.get(c)},
            has_art=any(e.tags.has_picture for e in folder_entries),
            year=_album_year(folder_entries),
            genre=genre.most_common(1)[0][0] if genre else "",
            bitrate=round(sum(rates) / len(rates)) if rates else None,
            missing=missing,
            low_bitrate=sum("bitrate" in e.issues for e in folder_entries),
            files=files,
        ))
    results.sort(key=lambda r: (r.artist.lower(), r.album.lower() or r.name.lower(), r.folder.lower()))
    if sort != "artist" or descending:
        value = _SORT_VALUES.get(sort, _SORT_VALUES["artist"])
        # Albums without a value go last either way; ties stay in artist order.
        with_value = [r for r in results if value(r) not in ("", None)]
        without = [r for r in results if value(r) in ("", None)]
        results = sorted(with_value, key=value, reverse=descending) + without
    return results


def low_bitrate_files(folder: str, exclude: set) -> list:
    return [t for t in folder_files(folder, exclude) if "bitrate" in issues_for(t)]


def first_with_art(folder: str) -> Optional[str]:
    folder = os.path.normpath(folder)
    with _lock:
        paths = sorted(p for p, e in _index.items() if os.path.dirname(p) == folder and e.tags.has_picture)
    return paths[0] if paths else None
