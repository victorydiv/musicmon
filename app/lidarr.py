"""Ask Lidarr to search for a better copy of an album in the library.

Lidarr does the searching, downloading and replacing. This module works out
which Lidarr album a folder is, and whether Lidarr's own quality rules would
accept a better copy, so a search that can't succeed is explained instead of
silently doing nothing.

It also tells Lidarr to rescan an artist after musicmon converts, moves or
renames their files, so Lidarr's records keep matching what's on disk.
"""
import json
import logging
import re
import ssl
import threading
import urllib.error
import urllib.request
from pathlib import Path

from app import config

log = logging.getLogger("musicmon.lidarr")

_MP3_320 = 4  # Lidarr's quality id for MP3-320

# Rescan once files have stopped changing for this long, so an album's tracks
# share one rescan.
_RESCAN_DELAY = 30.0
_rescan_lock = threading.Lock()
_rescan_folders: set = set()
_rescan_timer: threading.Timer | None = None


class LidarrError(Exception):
    pass


def enabled() -> bool:
    return bool(config.LIDARR_URL and config.LIDARR_API_KEY)


# --------------------------------------------------------------------------- HTTP

def _request(path: str, body: dict | None = None):
    req = urllib.request.Request(
        f"{config.LIDARR_URL}/api/v1/{path}",
        data=json.dumps(body).encode() if body is not None else None,
        headers={"X-Api-Key": config.LIDARR_API_KEY, "Content-Type": "application/json",
                 "Accept": "application/json"})
    context = None
    if config.LIDARR_URL.lower().startswith("https:") and not config.LIDARR_VERIFY_SSL:
        context = ssl._create_unverified_context()
    try:
        with urllib.request.urlopen(req, timeout=30, context=context) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            raise LidarrError("Lidarr rejected the API key. Check LIDARR_API_KEY.") from exc
        raise LidarrError(f"Lidarr returned an error (HTTP {exc.code}) for {path.split('?')[0]}.") from exc
    except ValueError as exc:
        raise LidarrError(f"{config.LIDARR_URL} didn't answer like Lidarr. Check LIDARR_URL "
                          "(include the URL base if you set one in Lidarr).") from exc
    except OSError as exc:  # includes URLError and timeouts
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, ssl.SSLCertVerificationError):
            hint = " Its certificate isn't trusted; set LIDARR_VERIFY_SSL=false to allow that."
        elif isinstance(reason, ssl.SSLError):
            hint = " That port doesn't seem to use HTTPS; try http:// in LIDARR_URL."
        else:
            hint = " Are both containers on the same Docker network?"
        raise LidarrError(f"Couldn't reach Lidarr at {config.LIDARR_URL} ({reason}).{hint}") from exc


# --------------------------------------------------------------------------- matching

def _parts(path: str) -> list:
    """Lower-cased path components, for paths from either OS."""
    return [p.lower() for p in re.split(r"[\\/]+", path) if p]


def _find_artist(artists: list, folder_parts: list, names: set) -> tuple:
    """(Lidarr artist, our path below the artist's folder). Compares folder
    names, as Lidarr may mount the library at a different path."""
    by_folder = {}
    for artist in artists:
        parts = _parts(artist.get("path") or "")
        if parts:
            by_folder.setdefault(parts[-1], []).append(artist)
    for i, part in enumerate(folder_parts):
        found = by_folder.get(part)
        if found:
            named = [a for a in found if (a.get("artistName") or "").lower() in names]
            return (named or found)[0], folder_parts[i + 1:]
    raise LidarrError("No artist in Lidarr uses this folder. Add the artist in Lidarr first.")


def _index(profile: dict, quality_id: int) -> int:
    """Position of a quality (or group) in the profile. Lidarr treats every
    quality within a group as equal."""
    for i, item in enumerate(profile["items"]):
        ids = [item.get("id")] if item.get("id") else []
        if item.get("quality"):
            ids.append(item["quality"]["id"])
        ids += [g["quality"]["id"] for g in item.get("items") or [] if g.get("quality")]
        if quality_id in ids:
            return i
    return 0


def _blocked(profile: dict, qualities: dict) -> str | None:
    """Why Lidarr would refuse any replacement for files of these qualities
    ({id: name}), or None if it would accept a better copy."""
    if profile.get("cutoffFormatScore"):
        return None  # custom formats can allow upgrades too; let Lidarr decide
    name, have = profile["name"], ", ".join(sorted(qualities.values()))
    where = f'In Lidarr, edit the "{name}" profile under Settings > Profiles'
    if not profile.get("upgradeAllowed"):
        return f'The "{name}" quality profile doesn\'t allow upgrades. {where} and turn on Upgrades Allowed.'
    current = [_index(profile, q) for q in qualities]
    top = _index(profile, _MP3_320)
    if min(current) >= top and _MP3_320 not in qualities:
        return (f'The "{name}" profile ranks these files ({have}) the same as or above MP3-320, so Lidarr '
                f"won't replace them. {where}, use Edit Groups to move MP3-320 out of its group and above "
                "the VBR qualities, then set Upgrade Until to MP3-320.")
    if min(current) >= _index(profile, profile["cutoff"]):
        return (f'These files ({have}) already meet the "{name}" profile\'s cutoff, so Lidarr won\'t replace '
                f"them. {where} and set Upgrade Until to MP3-320.")
    allowed = [i for i, item in enumerate(profile["items"]) if item.get("allowed")]
    if not any(i >= max(current) and i > min(current) for i in allowed):
        return f'The "{name}" profile doesn\'t allow anything better than {have}. {where} and tick MP3-320.'
    return None


# --------------------------------------------------------------------------- actions

def _rescan(artists: list) -> dict:
    return _request("command", {"name": "RescanFolders", "folders": [a["path"] for a in artists],
                                "artistIds": [a["id"] for a in artists], "addNewArtists": False})


def files_changed(*folders) -> None:
    """Have Lidarr rescan the artists these folders belong to, once things
    have been quiet for a while. Returns immediately; problems are only logged."""
    global _rescan_timer
    if not enabled():
        return
    with _rescan_lock:
        _rescan_folders.update(str(f) for f in folders)
        if _rescan_timer:
            _rescan_timer.cancel()
        _rescan_timer = threading.Timer(_RESCAN_DELAY, _rescan_changed)
        _rescan_timer.daemon = True
        _rescan_timer.start()


def _rescan_changed() -> None:
    with _rescan_lock:
        folders = sorted(_rescan_folders)
        _rescan_folders.clear()
    if not folders:
        return
    try:
        artists, found = _request("artist"), {}
        for folder in folders:
            try:
                relative = _parts(str(Path(folder).relative_to(Path(config.WATCH_DIR))))
                artist, _ = _find_artist(artists, relative, set())
            except (ValueError, LidarrError):  # outside the library, or not in Lidarr
                log.info("Not asking Lidarr to rescan %s: no artist in Lidarr uses it", folder)
                continue
            found[artist["id"]] = artist
        if found:
            _rescan(list(found.values()))
            log.info("Asked Lidarr to rescan %s", ", ".join(a.get("artistName") or a["path"] for a in found.values()))
    except LidarrError as exc:
        log.warning("Couldn't ask Lidarr to rescan: %s", exc)
    except Exception:
        log.exception("Lidarr rescan failed")


def search_better(folder: str, files: list) -> dict:
    """Start an album search for `files` (tagger.FileTags of the low-bitrate
    MP3s in `folder`). Returns {"message", "command"}."""
    relative = _parts(str(Path(folder).relative_to(Path(config.WATCH_DIR))))
    names = {n.lower() for f in files for n in (f.artist, f.album_artist) if n}
    artist, below = _find_artist(_request("artist"), relative, names)

    root = len(_parts(artist["path"]))
    track_files = _request(f"trackfile?artistId={int(artist['id'])}")
    known = {tuple(_parts(t["path"])[root:]): t for t in track_files if t.get("albumId")}
    matched = [known[key] for f in files if (key := (*below, f.filename.lower())) in known]
    if not matched:
        # Converted, renamed or moved since Lidarr last looked. Searching now
        # would use outdated qualities or leave duplicates behind.
        command = _rescan([artist])
        return {"message": "Lidarr doesn't have these files on record, so it's rescanning the artist's folder. "
                           "Try again when that's done. If this keeps happening, match the files in "
                           "Lidarr with Manual Import.", "command": command["id"]}

    profile = _request(f"qualityprofile/{int(artist['qualityProfileId'])}")
    searchable, reasons = [], []
    for album_id in sorted({t["albumId"] for t in matched}):
        album = _request(f"album/{int(album_id)}")
        stats = album.get("statistics") or {}
        complete = stats.get("trackFileCount", 0) >= stats.get("trackCount", 0)
        qualities = {t["quality"]["quality"]["id"]: t["quality"]["quality"]["name"]
                     for t in track_files if t.get("albumId") == album_id}
        # Lidarr skips its upgrade checks for albums with tracks missing.
        reason = _blocked(profile, qualities) if complete else None
        if reason:
            reasons.append(reason)
        else:
            searchable.append(album)
    if not searchable:
        raise LidarrError(reasons[0])

    command = _request("command", {"name": "AlbumSearch", "albumIds": [a["id"] for a in searchable]})
    titles = ", ".join(a["title"] for a in searchable)
    log.info("Asked Lidarr to search for a better copy of %s - %s", artist.get("artistName"), titles)
    message = f"Lidarr is searching for {titles}."
    if _index(profile, profile["cutoff"]) > _index(profile, _MP3_320):
        message += (f' Note: the "{profile["name"]}" profile upgrades past MP3-320, so Lidarr may keep '
                    "re-downloading albums after musicmon converts them to MP3.")
    return {"message": message, "command": command["id"]}


def command_status(command_id: int) -> dict:
    command = _request(f"command/{int(command_id)}")
    status = command.get("status", "")
    return {"done": status not in ("queued", "started"), "status": status, "message": command.get("message") or ""}
