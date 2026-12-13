"""Read and edit every tag field in a file, like Mp3tag's "Extended Tags".

Fields have the same names for FLACs and MP3s (ARTIST, COMPOSER, BPM, ...).
Only the fields being changed are touched; everything else in the file stays as
it was, including its ID3 version.
"""
import logging
import re
import threading
from pathlib import Path

from mutagen.flac import FLAC
from mutagen.id3 import (COMM, ID3, TDAT, TXXX, TYER, USLT, WXXX, Frames, ID3NoHeaderError,
                         TextFrame, UrlFrame)

log = logging.getLogger("musicmon.exttags")


class TagError(Exception):
    """A change that can't be stored; nothing has been written."""


_FRAMES = {  # field name -> ID3 frame, in the order fields are listed
    "TITLE": "TIT2", "ARTIST": "TPE1", "ALBUM": "TALB", "ALBUMARTIST": "TPE2", "TRACKNUMBER": "TRCK",
    "DISCNUMBER": "TPOS", "DATE": "TDRC", "GENRE": "TCON", "COMPOSER": "TCOM", "CONDUCTOR": "TPE3",
    "LYRICIST": "TEXT", "REMIXER": "TPE4", "GROUPING": "TIT1", "SUBTITLE": "TIT3", "DISCSUBTITLE": "TSST",
    "BPM": "TBPM", "INITIALKEY": "TKEY", "MOOD": "TMOO", "LANGUAGE": "TLAN", "PUBLISHER": "TPUB",
    "COPYRIGHT": "TCOP", "ISRC": "TSRC", "MEDIA": "TMED", "COMPILATION": "TCMP",
    "ORIGINALDATE": "TDOR", "RELEASEDATE": "TDRL", "ORIGINALARTIST": "TOPE", "ORIGINALALBUM": "TOAL",
    "ARTISTSORT": "TSOP", "ALBUMSORT": "TSOA", "ALBUMARTISTSORT": "TSO2", "TITLESORT": "TSOT",
    "COMPOSERSORT": "TSOC", "ENCODEDBY": "TENC", "ENCODERSETTINGS": "TSSE",
}
_NAMES = {frame: name for name, frame in _FRAMES.items()}
_NAMES["TORY"] = "ORIGINALDATE"  # ID3v2.3's version of it
_DATE_FRAMES = ("TDRC", "TYER", "TDAT", "TIME")
# Other common spellings, understood when editing an MP3.
_ALIASES = {
    "TRACK": "TRACKNUMBER", "DISC": "DISCNUMBER", "YEAR": "DATE", "ALBUM ARTIST": "ALBUMARTIST",
    "BAND": "ALBUMARTIST", "UNSYNCEDLYRICS": "LYRICS",
}
# Fields stored in frames that have a description: "COMMENT", "COMMENT:desc".
_DESCRIBED = {"COMMENT": "COMM", "LYRICS": "USLT", "WWW": "WXXX", "TXXX": "TXXX"}
_PICTURES = ("METADATA_BLOCK_PICTURE", "COVERART")  # binary, in FLAC comments

SUGGESTIONS = [*_FRAMES, "COMMENT", "LYRICS", "CATALOGNUMBER", "LABEL", "BARCODE", "TRACKTOTAL", "DISCTOTAL"]
_ORDER = {name: i for i, name in enumerate(SUGGESTIONS)}

_write_lock = threading.Lock()


def _is_mp3(path: str) -> bool:
    return path.lower().endswith(".mp3")


def _load_id3(path: str) -> ID3:
    try:
        return ID3(path, translate=False)  # keep the frames exactly as they are
    except ID3NoHeaderError:
        return ID3()


# --------------------------------------------------------------------------- reading

def _plain_frame(name: str):
    """The text or URL frame class `name` is the ID of, e.g. TOWN or WOAR."""
    cls = Frames.get(name)
    if cls and issubclass(cls, (TextFrame, UrlFrame)) and name not in ("TXXX", "WXXX", "COMM"):
        return cls
    return None


def _is_special(name: str) -> bool:
    """True if `name` means something other than a custom (TXXX) field."""
    return (name in _FRAMES or name in _ALIASES or name.partition(":")[0] in _DESCRIBED
            or _plain_frame(name) is not None)


def _field_name(frame) -> str:
    frame_id = frame.FrameID
    if frame_id == "TXXX":
        name = frame.desc.upper()
        return f"TXXX:{name}" if not name or _is_special(name) else name
    for prefix, described in _DESCRIBED.items():
        if frame_id == described:
            return f"{prefix}:{frame.desc.upper()}" if frame.desc else prefix
    return _NAMES.get(frame_id, frame_id)


def _id3_date(tags: ID3) -> list:
    def text(frame_id: str) -> list:
        return [str(v) for f in tags.getall(frame_id) for v in f.text if str(v)]

    if text("TDRC"):
        return text("TDRC")
    year, day = text("TYER"), text("TDAT")  # ID3v2.3: "1989" and "2011" (DDMM)
    if year and day and re.fullmatch(r"\d{4}", day[0]):
        return [f"{year[0]}-{day[0][2:]}-{day[0][:2]}"]
    return year


def _read_mp3(path: str) -> tuple:
    tags = _load_id3(path)
    fields: dict[str, list] = {}
    other = set()
    date = _id3_date(tags)
    if date:
        fields["DATE"] = date
    for frame in tags.values():
        frame_id = frame.FrameID
        if frame_id in _DATE_FRAMES:
            continue
        if frame_id == "TCON":
            values = frame.genres
        elif isinstance(frame, TextFrame):  # includes TXXX and COMM
            values = [str(v) for v in frame.text]
        elif isinstance(frame, USLT):
            values = [frame.text]
        elif isinstance(frame, UrlFrame):
            values = [frame.url]
        else:
            other.add("album art" if frame_id == "APIC" else frame_id)
            continue
        values = [v for v in values if v.strip()]
        if values:
            fields.setdefault(_field_name(frame), []).extend(values)
    return fields, other


def _read_flac(path: str) -> tuple:
    audio = FLAC(path)
    fields: dict[str, list] = {}
    other = {"album art"} if audio.pictures else set()
    for name, value in audio.tags or []:
        if name.upper() in _PICTURES:
            other.add("album art")
        elif value.strip():
            fields.setdefault(name.upper(), []).append(value)
    return fields, other


def read_fields(path: str) -> tuple:
    """({FIELD: [values]}, {names of things in the file that aren't text})"""
    return _read_mp3(path) if _is_mp3(path) else _read_flac(path)


def combined(paths: list) -> dict:
    """The fields of all the files together. A field is "varied" if the files
    don't all have the same value for it."""
    per_file, other = [], set()
    for path in paths:
        try:
            fields, extra = read_fields(path)
        except Exception as exc:
            raise TagError(f"Couldn't read {Path(path).name}: {exc}") from exc
        per_file.append(fields)
        other |= extra
    rows = []
    for name in sorted({n for f in per_file for n in f}, key=lambda n: (_ORDER.get(n, len(_ORDER)), n)):
        values = [f[name] for f in per_file if name in f]
        varied = len(values) < len(per_file) or any(v != values[0] for v in values)
        rows.append({
            "name": name, "varied": varied, "values": [] if varied else values[0],
            "have": len(values), "distinct": len({tuple(v) for v in values}),
        })
    return {"fields": rows, "other": sorted(other), "files": len(paths)}


# --------------------------------------------------------------------------- writing

def clean_changes(raw) -> dict:
    """Validate {name: [values]} from the browser. An empty list removes the field."""
    if not isinstance(raw, dict) or not raw:
        raise TagError("Nothing was changed.")
    changes = {}
    for name, values in raw.items():
        name = name.strip().upper()
        if not name or "=" in name or not name.isprintable():
            raise TagError("Field names can't be empty or contain = or line breaks.")
        if name in _PICTURES:
            raise TagError("Album art can't be edited here.")
        if name in changes:
            raise TagError(f"{name} was sent twice.")
        if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
            raise TagError(f"Bad value for {name}.")
        cleaned = [v.replace("\0", "").replace("\r\n", "\n").strip() for v in values]
        changes[name] = [v for v in cleaned if v]
    return changes


def _set_date(tags: ID3, values: list, v23: bool) -> None:
    for frame_id in _DATE_FRAMES:
        tags.delall(frame_id)
    if not values:
        return
    m = re.fullmatch(r"(\d{4})(?:-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01]))?", values[0])
    if len(values) > 1 or not m:
        raise TagError("DATE in an MP3 must be a single year (1989) or full date (1989-11-20).")
    if not v23:
        tags.add(Frames["TDRC"](encoding=3, text=values))
        return
    tags.add(TYER(encoding=3, text=m[1]))
    if m[2]:
        tags.add(TDAT(encoding=3, text=m[3] + m[2]))


def _set_described(tags: ID3, frame_id: str, desc: str, values: list) -> None:
    """COMM, USLT, WXXX or TXXX, reusing the description's spelling and language."""
    old = [f for f in tags.getall(frame_id) if f.desc.upper() == desc.upper()]
    for frame in old:
        del tags[frame.HashKey]
    if not values:
        return
    desc = old[0].desc if old else desc
    if frame_id == "TXXX":
        tags.add(TXXX(encoding=3, desc=desc, text=values))
        return
    lang = old[0].lang if old and frame_id != "WXXX" else "eng"
    if frame_id == "COMM":
        tags.add(COMM(encoding=3, lang=lang, desc=desc, text=values))
    elif len(values) > 1:
        raise TagError("Lyrics and web links in an MP3 can only have one value.")
    elif frame_id == "USLT":
        tags.add(USLT(encoding=3, lang=lang, desc=desc, text=values[0]))
    else:
        tags.add(WXXX(encoding=3, desc=desc, url=values[0]))


def _set_id3(tags: ID3, name: str, values: list, v23: bool) -> None:
    name = _ALIASES.get(name, name)
    if name == "DATE" or name in _DATE_FRAMES:
        _set_date(tags, values, v23)
        return
    prefix, _, desc = name.partition(":")
    if prefix in _DESCRIBED:
        _set_described(tags, _DESCRIBED[prefix], desc, values)
        return
    frame_id = _FRAMES.get(name, name)
    if name == "ORIGINALDATE":
        tags.delall("TDOR")
        tags.delall("TORY")
        frame_id = "TORY" if v23 else "TDOR"
        if v23 and any(not re.fullmatch(r"\d{4}", v) for v in values):
            raise TagError("ORIGINALDATE can only be a year in an MP3 with ID3v2.3 tags.")
    cls = _plain_frame(frame_id)
    if cls is None:
        _set_described(tags, "TXXX", name, values)
        return
    tags.delall(frame_id)
    if not values:
        return
    if issubclass(cls, UrlFrame):
        for value in values:
            tags.add(cls(url=value))
        return
    frame = cls(encoding=3, text=values)
    if [str(v) for v in frame.text] != values:  # date frames drop what they can't parse
        raise TagError(f"{name} must be a date like 1989 or 1989-11-20.")
    tags.add(frame)


def _prepare(path: str, changes: dict):
    """Apply the changes in memory; returns a function that saves them."""
    if _is_mp3(path):
        tags = _load_id3(path)
        # Files without ID3v2 tags get v2.3, like the ones the converter writes.
        v23 = not (tags.version[:2] == (2, 4) and tags.size)
        for name, values in changes.items():
            _set_id3(tags, name, values, v23)
        # v23_sep=None keeps multiple values apart instead of joining them with "/".
        return lambda: tags.save(path, v2_version=3 if v23 else 4, v23_sep=None)
    audio = FLAC(path)
    if audio.tags is None:
        audio.add_tags()
    for name, values in changes.items():
        if not re.fullmatch(r"[ -}]+", name):
            raise TagError(f"{name} can't be a field name in a FLAC (use plain letters and numbers).")
        if values:
            audio.tags[name] = values
        elif name in audio.tags:
            del audio.tags[name]
    return audio.save


def apply(paths: list, changes: dict) -> tuple:
    """Make the same changes to every file. Returns (number written, failures).
    Raises TagError, with no file touched, if a change isn't valid for one."""
    with _write_lock:
        for path in paths:
            try:
                _prepare(path, changes)
            except TagError:
                raise
            except Exception as exc:
                raise TagError(f"Nothing was changed. Couldn't update {Path(path).name}: {exc}") from exc
        written, failures = 0, []
        for path in paths:
            try:
                _prepare(path, changes)()
                written += 1
            except Exception as exc:
                log.exception("Writing tags failed for %s", path)
                failures.append(f"{Path(path).name}: {exc}")
    return written, failures
