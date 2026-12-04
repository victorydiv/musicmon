"""Read/write FLAC tags and match files to Discogs tracks (Mp3tag-style)."""
import difflib
import logging
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from mutagen.flac import FLAC, Picture

from app import converter

log = logging.getLogger("musicmon.tagger")


# --------------------------------------------------------------------------- reading

@dataclass
class FileTags:
    task_id: str
    path: str
    filename: str
    title: str = ""
    artist: str = ""
    album: str = ""
    album_artist: str = ""
    track: Optional[int] = None
    disc: Optional[int] = None
    duration: Optional[float] = None
    has_picture: bool = False


def _first(tags, key: str) -> str:
    values = tags.get(key) if tags else None
    return values[0].strip() if values else ""


def _leading_int(text: str) -> Optional[int]:
    m = re.match(r"\s*(\d+)", text or "")
    return int(m.group(1)) if m else None


def read_tags(path: str, task_id: str = "") -> FileTags:
    info = FileTags(task_id=task_id, path=path, filename=Path(path).name)
    try:
        audio = FLAC(path)
    except Exception as exc:  # unreadable/corrupt: still list the file
        log.warning("Couldn't read tags from %s: %s", path, exc)
        return info
    tags = audio.tags
    info.title = _first(tags, "title")
    info.artist = _first(tags, "artist")
    info.album = _first(tags, "album")
    info.album_artist = _first(tags, "albumartist") or _first(tags, "album artist")
    info.track = _leading_int(_first(tags, "tracknumber"))
    info.disc = _leading_int(_first(tags, "discnumber"))
    info.duration = audio.info.length if audio.info else None
    info.has_picture = bool(audio.pictures)
    return info


# --------------------------------------------------------------------------- matching

STRATEGIES = {
    "smart": "Title + duration",
    "title": "Title",
    "duration": "Duration",
    "tracknumber": "Current track #",
    "filename": "Filename order",
}

_LEADING_NUMBER = re.compile(r"^\s*(?:\d+\s*[-.]\s*)?\d+\s*(?:[-._)]|\s)\s*")


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    text = _LEADING_NUMBER.sub("", text)
    text = re.sub(r"[^\w\s]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _file_title(f: FileTags) -> str:
    return f.title or Path(f.filename).stem


def _title_score(f: FileTags, t) -> float:
    a, b = _norm(_file_title(f)), _norm(t.title)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def _duration_score(f: FileTags, t) -> Optional[float]:
    if not f.duration or not t.duration:
        return None
    return max(0.0, 1.0 - abs(f.duration - t.duration) / 30.0)


def _greedy(files, tracks, score, threshold: float) -> dict:
    pairs = []
    for f in files:
        for t in tracks:
            s = score(f, t)
            if s is not None and s >= threshold:
                pairs.append((s, f.task_id, t.index))
    pairs.sort(key=lambda p: -p[0])
    mapping: dict = {f.task_id: None for f in files}
    used = set()
    for s, fid, ti in pairs:
        if mapping[fid] is None and ti not in used:
            mapping[fid] = ti
            used.add(ti)
    return mapping


def auto_match(files: list, tracks: list, strategy: str) -> dict:
    """Map task_id -> track index (or None). One file per track, never two."""
    if strategy == "title":
        return _greedy(files, tracks, _title_score, 0.5)

    if strategy == "duration":
        return _greedy(files, tracks, _duration_score, 0.6)

    if strategy == "tracknumber":
        by_pos = {(t.disc, t.number): t.index for t in tracks}
        mapping, used = {}, set()
        for f in files:
            ti = by_pos.get((f.disc or 1, f.track)) if f.track else None
            mapping[f.task_id] = ti if ti not in used else None
            if ti is not None:
                used.add(ti)
        return mapping

    if strategy == "filename":
        ordered = sorted(files, key=lambda f: f.filename.lower())
        return {f.task_id: (tracks[i].index if i < len(tracks) else None)
                for i, f in enumerate(ordered)}

    # "smart": titles carry most weight (they survive bad numbering); duration
    # breaks ties and rescues files whose titles are missing/garbled.
    def smart(f, t):
        ts = _title_score(f, t)
        ds = _duration_score(f, t)
        return ts if ds is None else 0.75 * ts + 0.25 * ds

    mapping = _greedy(files, tracks, smart, 0.45)
    # Leftovers with no usable title: fall back to a close duration match.
    leftover = [f for f in files if mapping[f.task_id] is None]
    if leftover:
        used = {ti for ti in mapping.values() if ti is not None}
        free = [t for t in tracks if t.index not in used]
        mapping.update(_greedy(leftover, free, _duration_score, 0.9))
    return mapping


def all_matches(files: list, tracks: list) -> dict:
    return {name: auto_match(files, tracks, name) for name in STRATEGIES}


# --------------------------------------------------------------------------- writing

def filename_for(track, disc_total: int, ext: str = ".flac") -> str:
    prefix = f"{track.disc}-{track.number:02d}" if disc_total > 1 else f"{track.number:02d}"
    title = converter.sanitize_name(track.title, "Track")
    return f"{prefix} - {title}{ext}"


def _image_mime(data: bytes) -> str:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    return "image/jpeg"


def write_tags(path: str, album: dict, track, track_total: int, disc_total: int,
               cover: Optional[bytes]) -> bool:
    """Write album + track tags into a FLAC. Adds `cover` only if the file has
    no picture yet. Returns True if a picture was embedded."""
    audio = FLAC(path)
    if audio.tags is None:
        audio.add_tags()
    tags = audio.tags

    values = {
        "TITLE": track.title,
        "ARTIST": track.artist or album.get("album_artist", ""),
        "ALBUM": album.get("album", ""),
        "ALBUMARTIST": album.get("album_artist", ""),
        "TRACKNUMBER": str(track.number),
        "TRACKTOTAL": str(track_total),
        "DISCNUMBER": str(track.disc),
        "DISCTOTAL": str(disc_total),
        "DATE": album.get("year", ""),
        "GENRE": album.get("genre", ""),
        "LABEL": album.get("label", ""),
        "CATALOGNUMBER": album.get("catno", ""),
        "DISCOGS_RELEASE_ID": str(album.get("release_id", "")),
    }
    # Clear alternative spellings so players don't see stale duplicates.
    for stale in ("TOTALTRACKS", "TOTALDISCS", "ALBUM ARTIST", "YEAR", "PUBLISHER", "ORGANIZATION"):
        if stale in tags:
            del tags[stale]
    for key, value in values.items():
        value = (value or "").strip()
        if value:
            tags[key] = value
        elif key in tags:
            del tags[key]
    # ffmpeg turns "publisher" into the MP3's TPUB frame; LABEL alone would only
    # become a custom TXXX frame.
    if values["LABEL"]:
        tags["PUBLISHER"] = values["LABEL"]

    embedded = False
    if cover and not audio.pictures:
        pic = Picture()
        pic.type = 3  # front cover
        pic.mime = _image_mime(cover)
        pic.desc = "Front Cover"
        pic.data = cover
        audio.add_picture(pic)
        embedded = True

    audio.save()
    return embedded
