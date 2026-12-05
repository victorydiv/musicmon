"""Small SQLite store under DATA_DIR, so the library index and Discogs track
counts survive restarts. If DATA_DIR isn't writable, everything still works,
just in memory like before."""
import json
import logging
import os
import sqlite3
import threading
import time
from typing import Optional

from app import config

log = logging.getLogger("musicmon.db")

# Bump when the stored tag fields change, so old rows get re-read.
LIBRARY_SCHEMA = 1

_conn: Optional[sqlite3.Connection] = None
_lock = threading.Lock()
_opened = False


def _open() -> Optional[sqlite3.Connection]:
    global _conn, _opened
    if _opened:
        return _conn
    _opened = True
    path = os.path.join(config.DATA_DIR, "musicmon.db")
    try:
        os.makedirs(config.DATA_DIR, exist_ok=True)
        conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
        row = conn.execute("SELECT value FROM meta WHERE key='library_schema'").fetchone()
        if not row or int(row[0]) != LIBRARY_SCHEMA:
            conn.execute("DROP TABLE IF EXISTS library")
            conn.execute("INSERT OR REPLACE INTO meta VALUES ('library_schema', ?)", (str(LIBRARY_SCHEMA),))
        conn.execute("""CREATE TABLE IF NOT EXISTS library (
            path TEXT PRIMARY KEY, mtime REAL NOT NULL, size INTEGER NOT NULL, tags TEXT NOT NULL)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS release_tracks (
            release_id INTEGER PRIMARY KEY, tracks INTEGER NOT NULL, fetched REAL NOT NULL)""")
        _conn = conn
        log.info("Using database %s", path)
    except (OSError, sqlite3.Error) as exc:
        log.warning("Can't use %s (%s); the library index won't be kept between restarts. "
                    "Mount a writable folder at %s to fix this.", path, exc, config.DATA_DIR)
        _conn = None
    return _conn


# --------------------------------------------------------------------------- library

def load_library() -> list:
    """[(path, (mtime, size), tags dict)] for every stored file."""
    with _lock:
        conn = _open()
        if not conn:
            return []
        rows = conn.execute("SELECT path, mtime, size, tags FROM library").fetchall()
    out = []
    for path, mtime, size, tags in rows:
        try:
            out.append((path, (mtime, size), json.loads(tags)))
        except ValueError:
            continue
    return out


def save_library(upserts: list, deletes: list = ()) -> None:
    """upserts: [(path, (mtime, size), tags dict)]; deletes: [path]."""
    if not upserts and not deletes:
        return
    with _lock:
        conn = _open()
        if not conn:
            return
        try:
            conn.execute("BEGIN")
            conn.executemany("INSERT OR REPLACE INTO library VALUES (?, ?, ?, ?)",
                             [(p, s[0], s[1], json.dumps(t)) for p, s, t in upserts])
            conn.executemany("DELETE FROM library WHERE path = ?", [(p,) for p in deletes])
            conn.execute("COMMIT")
        except sqlite3.Error as exc:
            conn.execute("ROLLBACK")
            log.warning("Couldn't save library index: %s", exc)


# --------------------------------------------------------------------------- Discogs

def get_track_counts(release_ids: list) -> dict:
    if not release_ids:
        return {}
    with _lock:
        conn = _open()
        if not conn:
            return {}
        marks = ",".join("?" * len(release_ids))
        rows = conn.execute(f"SELECT release_id, tracks FROM release_tracks WHERE release_id IN ({marks})",
                            [int(r) for r in release_ids]).fetchall()
    return {rid: n for rid, n in rows}


def save_track_count(release_id: int, tracks: int) -> None:
    with _lock:
        conn = _open()
        if not conn:
            return
        try:
            conn.execute("INSERT OR REPLACE INTO release_tracks VALUES (?, ?, ?)",
                         (int(release_id), int(tracks), time.time()))
        except sqlite3.Error as exc:
            log.warning("Couldn't save track count: %s", exc)
