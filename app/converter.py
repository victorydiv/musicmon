import logging
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

from app import config, state

log = logging.getLogger("musicmon.converter")

# Held while checking a destination is free and moving a file there, so two
# workers can't both pick the same name and overwrite each other.
_move_lock = threading.Lock()

_INVALID_FOLDER_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')

# "Album (2001)", as Lidarr names album folders by default.
_YEAR_SUFFIX = re.compile(r"\s*[(\[]\d{4}[)\]]\s*$")
# "CD 01", "Disc 2", "Digital Media 01", '12" Vinyl 01': one disc of an album.
_DISC_FOLDER = re.compile(
    r"(?:.*\W)?(?:cd|sacd|hdcd|cd-r|dis[ck]|dvd|dvd-audio|dvd-video|blu-ray|vinyl|cassette|media|medium)"
    r"[\s_-]*\d{1,2}", re.IGNORECASE)


def wait_until_stable(path: Path) -> bool:
    """Poll the file's size until it stops changing (or it disappears/times out).

    Returns True once the file has been stable for STABILITY_SECONDS, or False
    if the file vanished or the overall wait exceeded STABILITY_TIMEOUT.
    """
    deadline = time.monotonic() + config.STABILITY_TIMEOUT
    last_size = -1
    stable_since = None

    while time.monotonic() < deadline:
        try:
            size = path.stat().st_size
        except FileNotFoundError:
            log.debug("File disappeared while waiting for stability: %s", path)
            return False

        now = time.monotonic()
        if size != last_size:
            last_size = size
            stable_since = now
        elif stable_since is not None and (now - stable_since) >= config.STABILITY_SECONDS:
            return True

        time.sleep(config.STABILITY_POLL_INTERVAL)

    log.warning("Timed out waiting for file to stabilize: %s", path)
    return False


def read_album_tag(path: Path) -> str | None:
    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-show_entries", "format_tags=album",
                "-of", "default=noprint_wrappers=1:nokey=1",
                str(path),
            ],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=30,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    value = result.stdout.strip()
    return value or None


_FOLDER_COVER_NAMES = ("cover", "folder", "front", "album", "albumart")
_IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp")


def has_embedded_art(path: Path) -> bool | None:
    """True if the file carries embedded album art (which the MP3 will keep).

    Returns None if the file couldn't be probed.
    """
    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "error", "-select_streams", "v",
                "-show_entries", "stream=index", "-of", "csv=p=0", str(path),
            ],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, timeout=30,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return bool(result.stdout.strip())


def extract_cover_thumbnail(path: Path, size: int = 160) -> bytes | None:
    """Return a small JPEG thumbnail of the art embedded in `path`, or None."""
    if not path.exists():
        return None
    return _ffmpeg_thumbnail(["-i", str(path), "-map", "0:v:0"], size)


def find_folder_cover(folder: Path) -> Path | None:
    """A cover image sitting in `folder` (cover.jpg, folder.jpg, ...), if any."""
    try:
        images = [p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in _IMAGE_EXTS]
    except OSError:
        return None
    if not images:
        return None
    by_stem = {p.stem.lower(): p for p in images}
    for name in _FOLDER_COVER_NAMES:
        if name in by_stem:
            return by_stem[name]
    return sorted(images)[0]


def _ffmpeg_thumbnail(input_args: list[str], size: int) -> bytes | None:
    cmd = [
        "ffmpeg", "-nostdin", "-v", "error", *input_args,
        "-frames:v", "1",
        "-vf", f"scale={size}:{size}:force_original_aspect_ratio=increase,crop={size}:{size}",
        "-c:v", "mjpeg", "-q:v", "4",
        "-f", "image2pipe", "-",
    ]
    try:
        result = subprocess.run(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=30,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0 or not result.stdout:
        return None
    return result.stdout


def sanitize_name(name: str, fallback: str) -> str:
    """Make `name` safe as a single file/folder name component."""
    cleaned = _INVALID_FOLDER_CHARS.sub("_", name).strip().rstrip(".")
    return cleaned or fallback


def sanitize_folder_name(name: str) -> str:
    return sanitize_name(name, "Unknown Album")


def _letters(name: str) -> str:
    """Just the letters and digits, as programs replace the characters that
    aren't allowed in folder names differently ("A: B" -> "A - B" or "A_ B")."""
    return "".join(c for c in name.casefold() if c.isalnum())


def _named_after(folder: Path, album: str) -> bool:
    """True if `folder` is called `album`, with or without a year after it."""
    names = {folder.name, _YEAR_SUFFIX.sub("", folder.name)}
    target = sanitize_folder_name(album).strip().lower()
    if any(n.strip().lower() == target for n in names):
        return True
    want = _letters(album)
    return bool(want) and any(_letters(n) == want for n in names)


def in_album_folder(path: Path, album: str) -> bool:
    """True if the file already sits in its album's folder, or in a disc
    folder ("CD 01") inside it."""
    folder = path.parent
    return _named_after(folder, album) or (
        _DISC_FOLDER.fullmatch(folder.name.strip()) is not None and _named_after(folder.parent, album))


def proposed_dest_dir(path: Path, album: str | None) -> Path:
    """Folder a file should end up in: a sibling folder named after its album,
    unless it already sits in one (or album organizing is off)."""
    if not config.ORGANIZE_BY_ALBUM or not album or in_album_folder(path, album):
        return path.parent
    return path.parent / sanitize_folder_name(album)


def ensure_album_folder(src: Path) -> Path:
    """Move src into a sibling folder named after its ALBUM tag, if not already there."""
    album = read_album_tag(src)
    target_dir = proposed_dest_dir(src, album)
    if target_dir == src.parent:
        return src

    target_path = target_dir / src.name
    if target_path.exists():
        log.warning("Album folder target already exists, leaving in place: %s", target_path)
        return src

    target_dir.mkdir(parents=True, exist_ok=True)
    state.mark_ignored(target_path)
    log.info("Moving into album folder: %s -> %s", src, target_path)
    try:
        shutil.move(str(src), str(target_path))
    except OSError as exc:
        log.error("Failed to move %s into album folder: %s", src, exc)
        return src
    return target_path


def convert_file(src: Path) -> bool:
    """Fully-automatic path: wait, organize, then transcode. Used when
    REQUIRE_APPROVAL is disabled.
    """
    if not src.exists():
        return False

    if not wait_until_stable(src):
        return False

    if config.ORGANIZE_BY_ALBUM:
        src = ensure_album_folder(src)

    return transcode(src)


def execute_task(task) -> bool:
    """Apply an approved (possibly user-edited) task: move, then transcode unless
    the file is already an MP3."""
    src = Path(task.source)
    if not src.exists():
        log.error("Source no longer exists: %s", src)
        return False

    if not wait_until_stable(src):
        return False

    dest_dir = Path(task.dest_dir)
    final_src = dest_dir / task.filename
    if task.move_only and final_src.suffix.lower() != ".mp3":
        raise ValueError("Filename must end in .mp3")

    if final_src != src:
        dest_dir.mkdir(parents=True, exist_ok=True)
        with _move_lock:
            if final_src.exists():
                raise FileExistsError(f"Already exists, not overwritten: {final_src}")
            if not task.move_only:
                state.mark_ignored(final_src)
            log.info("Moving: %s -> %s", src, final_src)
            try:
                shutil.move(str(src), str(final_src))
            except OSError as exc:
                log.error("Failed to move %s: %s", src, exc)
                return False
        src = final_src

    return True if task.move_only else transcode(src)


def transcode(src: Path) -> bool:
    """Convert a FLAC file at `src` to a 320kbps-style MP3 in place.

    Returns True if the conversion (and optional deletion of the source)
    succeeded, False otherwise.
    """
    dest = src.with_suffix(".mp3")

    if dest.exists() and not config.OVERWRITE_EXISTING:
        log.warning("Destination already exists, skipping: %s", dest)
        return False

    tmp_dest = dest.with_suffix(".mp3.part")

    cmd = [
        "ffmpeg", "-y",
        "-i", str(src),
        "-map", "0:a:0",
        "-map", "0:v:0?",
        "-codec:a", "libmp3lame",
        "-b:a", config.MP3_BITRATE,
        "-codec:v", "copy",
        "-map_metadata", "0",
        "-id3v2_version", "3",
        "-f", "mp3",
        str(tmp_dest),
    ]

    log.info("Converting: %s -> %s", src, dest)
    try:
        result = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
        )
    except FileNotFoundError:
        log.error("ffmpeg executable not found; is it installed in the image?")
        return False

    if result.returncode != 0 or not tmp_dest.exists() or tmp_dest.stat().st_size == 0:
        log.error(
            "ffmpeg failed for %s (exit %s):\n%s", src, result.returncode, result.stdout
        )
        tmp_dest.unlink(missing_ok=True)
        return False

    os.replace(tmp_dest, dest)

    if config.DELETE_ORIGINAL:
        try:
            src.unlink()
        except OSError as exc:
            log.error("Converted %s but failed to delete original: %s", src, exc)
            return False

    log.info("Done: %s", dest)
    return True
