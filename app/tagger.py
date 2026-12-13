"""Read/write FLAC tags and match files to Discogs tracks (Mp3tag-style)."""
import difflib
import logging
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from mutagen.flac import FLAC, Picture
from mutagen.id3 import (APIC, ID3, TALB, TCON, TDRC, TIT2, TPE1, TPE2, TPOS, TPUB, TRCK, TXXX,
                         ID3NoHeaderError)
from mutagen.mp3 import MP3, BitrateMode

from app import converter

log = logging.getLogger("musicmon.tagger")

AUDIO_EXTS = (".flac", ".mp3")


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
    year: str = ""
    duration: Optional[float] = None
    has_picture: bool = False
    bitrate: Optional[int] = None  # kbps; the average for VBR
    vbr: bool = False              # variable or average bitrate (MP3 only)
    track_total: Optional[int] = None  # tracks on the disc, if the tags say
    genre: str = ""                # several are joined with "; "


def _first(tags, key: str) -> str:
    values = tags.get(key) if tags else None
    return values[0].strip() if values else ""


def _leading_int(text: str) -> Optional[int]:
    m = re.match(r"\s*(\d+)", text or "")
    return int(m.group(1)) if m else None


def read_tags(path: str, task_id: str = "") -> FileTags:
    """Read the tags we care about from a FLAC or MP3. `task_id` is the caller's
    id for the file (a queue task id, or a library file id)."""
    info = FileTags(task_id=task_id, path=path, filename=Path(path).name)
    try:
        if Path(path).suffix.lower() == ".mp3":
            _read_mp3(path, info)
        else:
            _read_flac(path, info)
    except Exception as exc:  # unreadable/corrupt: still list the file
        log.warning("Couldn't read tags from %s: %s", path, exc)
    return info


def _total(text: str) -> Optional[int]:
    """The 12 in a "3/12" track number."""
    return _leading_int(text.partition("/")[2])


def _kbps(audio) -> Optional[int]:
    return round(audio.info.bitrate / 1000) or None


def _read_flac(path: str, info: FileTags) -> None:
    audio = FLAC(path)
    tags = audio.tags
    info.title = _first(tags, "title")
    info.artist = _first(tags, "artist")
    info.album = _first(tags, "album")
    info.album_artist = _first(tags, "albumartist") or _first(tags, "album artist")
    info.track = _leading_int(_first(tags, "tracknumber"))
    info.disc = _leading_int(_first(tags, "discnumber"))
    info.year = (_first(tags, "date") or _first(tags, "year"))[:4]
    info.duration = audio.info.length if audio.info else None
    info.has_picture = bool(audio.pictures)
    info.bitrate = _kbps(audio)
    info.track_total = (_total(_first(tags, "tracknumber")) or _leading_int(_first(tags, "tracktotal"))
                        or _leading_int(_first(tags, "totaltracks")))
    info.genre = "; ".join(g.strip() for g in (tags.get("genre") if tags else None) or [] if g.strip())


def _read_mp3(path: str, info: FileTags) -> None:
    audio = MP3(path)
    tags = audio.tags

    def text(frame_id: str) -> str:
        frame = tags.get(frame_id) if tags else None
        return str(frame.text[0]).strip() if frame is not None and frame.text else ""

    info.title = text("TIT2")
    info.artist = text("TPE1")
    info.album = text("TALB")
    info.album_artist = text("TPE2")
    info.track = _leading_int(text("TRCK"))
    info.disc = _leading_int(text("TPOS"))
    info.year = (text("TDRC") or text("TYER"))[:4]
    info.duration = audio.info.length if audio.info else None
    info.has_picture = bool(tags.getall("APIC")) if tags else False
    info.bitrate = _kbps(audio)
    info.track_total = _total(text("TRCK"))
    genre = tags.get("TCON") if tags else None
    info.genre = "; ".join(g.strip() for g in genre.genres if g.strip()) if genre is not None else ""
    info.vbr = audio.info.bitrate_mode in (BitrateMode.VBR, BitrateMode.ABR)


def filename_matches_title(filename: str, title: str) -> bool:
    """True if the filename reads as the title, ignoring a leading track number,
    an 'Artist - ' prefix, case and punctuation."""
    if not title:
        return True  # nothing to compare against; "missing title" covers it
    stem, want = _norm(Path(filename).stem), _norm(title)
    return bool(want) and (stem == want or stem.endswith(" " + want))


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
    """Write album + track tags into a FLAC or MP3. Adds `cover` only if the
    file has no picture yet. Returns True if a picture was embedded."""
    if Path(path).suffix.lower() == ".mp3":
        return _write_mp3(path, album, track, track_total, disc_total, cover)
    return _write_flac(path, album, track, track_total, disc_total, cover)


def _write_mp3(path: str, album: dict, track, track_total: int, disc_total: int,
               cover: Optional[bytes]) -> bool:
    try:
        tags = ID3(path)
    except ID3NoHeaderError:
        tags = ID3()

    def put(cls, value: str) -> None:
        tags.delall(cls.__name__)
        value = (value or "").strip()
        if value:
            tags.add(cls(encoding=3, text=value))

    def put_txxx(desc: str, value: str) -> None:
        tags.delall(f"TXXX:{desc}")
        value = (value or "").strip()
        if value:
            tags.add(TXXX(encoding=3, desc=desc, text=value))

    put(TIT2, track.title)
    put(TPE1, track.artist or album.get("album_artist", ""))
    put(TALB, album.get("album", ""))
    put(TPE2, album.get("album_artist", ""))
    put(TRCK, f"{track.number}/{track_total}")
    put(TPOS, f"{track.disc}/{disc_total}")
    put(TDRC, album.get("year", ""))
    put(TCON, album.get("genre", ""))
    put(TPUB, album.get("label", ""))
    put_txxx("CATALOGNUMBER", album.get("catno", ""))
    put_txxx("DISCOGS_RELEASE_ID", str(album.get("release_id", "")))

    embedded = False
    if cover and not tags.getall("APIC"):
        tags.add(APIC(encoding=3, mime=_image_mime(cover), type=3, desc="Front Cover", data=cover))
        embedded = True
    # v2.3 to match what the converter writes (widest player support).
    tags.save(path, v2_version=3)
    return embedded


def _write_flac(path: str, album: dict, track, track_total: int, disc_total: int,
                cover: Optional[bytes]) -> bool:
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
