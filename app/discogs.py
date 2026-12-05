"""Minimal Discogs API client: search, master versions, release lookup.

Every endpoint requires a personal access token (config.DISCOGS_TOKEN).
"""
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Optional

from app import config, db

log = logging.getLogger("musicmon.discogs")

API = "https://api.discogs.com"
USER_AGENT = "musicmon/1.0 +https://github.com/victorydiv/musicmon"
PER_PAGE = 25
FORMATS = {"": "Any format", "CD": "CD", "Vinyl": "Vinyl", "File": "Digital", "Cassette": "Cassette"}


class DiscogsError(Exception):
    pass


# --------------------------------------------------------------------------- HTTP

_rate_lock = threading.Lock()
_remaining: Optional[int] = None

_cache: dict[str, tuple[float, object]] = {}
_cache_lock = threading.Lock()
_CACHE_TTL = 15 * 60
_CACHE_MAX = 200


def enabled() -> bool:
    return bool(config.DISCOGS_TOKEN)


def _headers() -> dict:
    return {
        "User-Agent": USER_AGENT,
        "Authorization": f"Discogs token={config.DISCOGS_TOKEN}",
    }


def _request(url: str) -> tuple[bytes, dict]:
    """GET with Discogs' auth headers, gentle rate limiting and one retry on 429."""
    global _remaining
    for attempt in range(2):
        with _rate_lock:
            if _remaining is not None and _remaining <= 2:
                time.sleep(2)  # the window is 60s rolling; ease off near the limit
        req = urllib.request.Request(url, headers=_headers())
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                body = resp.read()
                headers = {k.lower(): v for k, v in resp.headers.items()}
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and attempt == 0:
                log.warning("Discogs rate limit hit; backing off")
                time.sleep(5)
                continue
            try:
                message = json.loads(exc.read()).get("message", "")
            except Exception:
                message = ""
            if exc.code == 401:
                raise DiscogsError("Discogs rejected the token (check DISCOGS_TOKEN).") from exc
            if exc.code == 404:
                raise DiscogsError("Not found on Discogs.") from exc
            raise DiscogsError(f"Discogs error {exc.code}: {message or exc.reason}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            raise DiscogsError(f"Couldn't reach Discogs: {exc}") from exc
        with _rate_lock:
            try:
                _remaining = int(headers.get("x-discogs-ratelimit-remaining", ""))
            except ValueError:
                pass
        return body, headers
    raise DiscogsError("Discogs rate limit exceeded; try again in a minute.")


def _get_json(path: str, params: Optional[dict] = None) -> dict:
    url = API + path
    if params:
        url += "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v not in (None, "")})
    now = time.time()
    with _cache_lock:
        hit = _cache.get(url)
        if hit and now - hit[0] < _CACHE_TTL:
            return hit[1]  # type: ignore[return-value]
    body, _ = _request(url)
    data = json.loads(body)
    with _cache_lock:
        if len(_cache) >= _CACHE_MAX:
            for key, _v in sorted(_cache.items(), key=lambda kv: kv[1][0])[: _CACHE_MAX // 4]:
                _cache.pop(key, None)
        _cache[url] = (now, data)
    return data


def fetch_image(url: str) -> Optional[bytes]:
    try:
        body, _ = _request(url)
    except DiscogsError as exc:
        log.warning("Couldn't download cover art %s: %s", url, exc)
        return None
    return body or None


# --------------------------------------------------------------------------- search

@dataclass
class Candidate:
    """One row in a search / versions list."""
    id: int
    title: str
    year: str = ""
    country: str = ""
    format: str = ""
    label: str = ""
    catno: str = ""
    thumb: str = ""
    master_id: Optional[int] = None


@dataclass
class Page:
    items: list
    page: int = 1
    pages: int = 1
    total: int = 0


def _pagination(data: dict, items: list) -> Page:
    p = data.get("pagination") or {}
    return Page(items=items, page=int(p.get("page") or 1), pages=int(p.get("pages") or 1),
                total=int(p.get("items") or len(items)))


def _dedupe(values) -> list:
    seen, out = set(), []
    for v in values or []:
        if v and v not in seen:
            seen.add(v)
            out.append(v)
    return out


def search(artist: str = "", album: str = "", query: str = "", fmt: str = "", page: int = 1) -> Page:
    params = {"type": "release", "per_page": PER_PAGE, "page": max(1, page), "format": fmt}
    if query:
        params["q"] = query
    else:
        params["artist"] = artist
        params["release_title"] = album
    data = _get_json("/database/search", params)
    items = [
        Candidate(
            id=int(r["id"]),
            title=r.get("title", ""),
            year=str(r.get("year") or ""),
            country=r.get("country", "") or "",
            format=", ".join(_dedupe(r.get("format"))),
            label=", ".join(_dedupe(r.get("label"))[:2]),
            catno=r.get("catno", "") or "",
            thumb=r.get("thumb", "") or "",
            master_id=int(r["master_id"]) if r.get("master_id") else None,
        )
        for r in data.get("results", [])
        if r.get("type", "release") == "release"
    ]
    return _pagination(data, items)


def master_versions(master_id: int, fmt: str = "", page: int = 1) -> tuple[str, Page]:
    """All pressings of a master release. Returns (master title, page of candidates)."""
    data = _get_json(f"/masters/{int(master_id)}/versions",
                     {"per_page": PER_PAGE, "page": max(1, page), "format": fmt})
    items = [
        Candidate(
            id=int(v["id"]),
            title=v.get("title", ""),
            year=str(v.get("released") or "")[:4],
            country=v.get("country", "") or "",
            format=v.get("format", "") or "",
            label=v.get("label", "") or "",
            catno=v.get("catno", "") or "",
            thumb=v.get("thumb", "") or "",
            master_id=int(master_id),
        )
        for v in data.get("versions", [])
    ]
    try:
        master_title = _get_json(f"/masters/{int(master_id)}").get("title", "")
    except DiscogsError:
        master_title = ""
    return master_title, _pagination(data, items)


_RELEASE_REF = re.compile(r"(?:release[s]?/|\[r)(\d+)|^\s*r?(\d+)\s*$", re.IGNORECASE)


def parse_release_ref(text: str) -> Optional[int]:
    """Accept a Discogs release URL, '[r123]', 'r123' or a bare id."""
    m = _RELEASE_REF.search(text or "")
    if not m:
        return None
    return int(m.group(1) or m.group(2))


# --------------------------------------------------------------------------- release

@dataclass
class TrackInfo:
    index: int          # position in AlbumInfo.tracks
    position: str       # as printed on Discogs: "A1", "1-03", "5"
    disc: int
    number: int         # track number within its disc
    title: str
    artist: str
    duration: Optional[float]  # seconds

    @property
    def duration_text(self) -> str:
        return format_duration(self.duration)


@dataclass
class AlbumInfo:
    release_id: int
    title: str
    album_artist: str
    year: str
    genre: str
    label: str
    catno: str
    country: str
    format: str
    cover_url: str
    cover_thumb: str
    tracks: list = field(default_factory=list)

    @property
    def disc_total(self) -> int:
        return max((t.disc for t in self.tracks), default=1)

    def tracks_on_disc(self, disc: int) -> int:
        return sum(1 for t in self.tracks if t.disc == disc)


_ARTIST_SUFFIX = re.compile(r"\s*\(\d+\)$")
_DISC_POSITION = re.compile(r"^(?:cd|dvd|disc|disk|lp)?\s*(\d+)\s*[-.:]\s*\d+", re.IGNORECASE)


def _clean_artist(name: str) -> str:
    return _ARTIST_SUFFIX.sub("", (name or "").strip()).rstrip("*").strip()


def join_artists(artists) -> str:
    out = ""
    for i, a in enumerate(artists or []):
        name = _clean_artist(a.get("anv") or a.get("name") or "")
        out += name
        join = (a.get("join") or "").strip()
        if i < len(artists) - 1:
            out += ", " if join in ("", ",") else f" {join} "
    out = out.strip()
    return "Various Artists" if out.lower() == "various" else out


def parse_duration(text: str) -> Optional[float]:
    parts = (text or "").strip().split(":")
    try:
        nums = [int(p) for p in parts if p != ""]
    except ValueError:
        return None
    if not nums:
        return None
    seconds = 0
    for n in nums:
        seconds = seconds * 60 + n
    return float(seconds) or None


def format_duration(seconds: Optional[float]) -> str:
    if not seconds:
        return ""
    s = int(round(seconds))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def _disc_for(position: str) -> Optional[int]:
    m = _DISC_POSITION.match(position or "")
    return int(m.group(1)) if m else None


def normalize(release: dict) -> AlbumInfo:
    album_artist = join_artists(release.get("artists"))

    # Flatten the tracklist: skip headings; an "index" track (a medley with
    # sub-parts) is one audio track on the disc, so keep it as a single entry.
    raw = []
    for t in release.get("tracklist", []):
        kind = t.get("type_", "track")
        if kind == "track":
            raw.append(t)
        elif kind == "index":
            subs = t.get("sub_tracks") or []
            pos = t.get("position") or (subs[0].get("position", "") if subs else "")
            dur = t.get("duration") or ""
            if not dur and subs:
                total = sum(parse_duration(s.get("duration", "")) or 0 for s in subs)
                dur = format_duration(total) if total else ""
            raw.append({**t, "position": re.sub(r"[a-z]$", "", pos), "duration": dur})

    tracks: list[TrackInfo] = []
    per_disc: dict[int, int] = {}
    current_disc = 1
    for t in raw:
        position = (t.get("position") or "").strip()
        disc = _disc_for(position)
        if disc is None:
            disc = current_disc
        current_disc = disc
        per_disc[disc] = per_disc.get(disc, 0) + 1
        tracks.append(TrackInfo(
            index=len(tracks),
            position=position,
            disc=disc,
            number=per_disc[disc],
            title=(t.get("title") or "").strip(),
            artist=join_artists(t.get("artists")) or album_artist,
            duration=parse_duration(t.get("duration", "")),
        ))

    # Renumber discs 1..N in case Discogs positions start at e.g. 2.
    disc_ids = sorted({t.disc for t in tracks})
    remap = {d: i + 1 for i, d in enumerate(disc_ids)}
    for t in tracks:
        t.disc = remap[t.disc]

    images = release.get("images") or []
    primary = next((i for i in images if i.get("type") == "primary"), images[0] if images else {})
    labels = release.get("labels") or []
    formats = release.get("formats") or []
    fmt = "; ".join(
        ", ".join(_dedupe([f.get("name", "")] + list(f.get("descriptions") or [])))
        for f in formats
    )

    return AlbumInfo(
        release_id=int(release.get("id") or 0),
        title=(release.get("title") or "").strip(),
        album_artist=album_artist,
        year=str(release.get("year") or "") if release.get("year") else (release.get("released") or "")[:4],
        genre="; ".join(_dedupe(release.get("genres"))),
        label=_clean_artist(labels[0].get("name", "")) if labels else "",
        catno=(labels[0].get("catno") or "").strip() if labels else "",
        country=release.get("country", "") or "",
        format=fmt,
        cover_url=primary.get("uri", "") or "",
        cover_thumb=primary.get("uri150", "") or primary.get("uri", "") or "",
        tracks=tracks,
    )


def get_release(release_id: int) -> AlbumInfo:
    info = normalize(_get_json(f"/releases/{int(release_id)}"))
    db.save_track_count(info.release_id or release_id, len(info.tracks))
    return info


def track_counts(release_ids: list, fetch_limit: int = 4) -> tuple[dict, list]:
    """Track counts (as the preview page counts them) for search rows. Search
    results don't include them, so each needs a release lookup; counts are
    stored in the database, and at most `fetch_limit` are fetched per call so
    the page can fill them in progressively. Returns (counts, still missing)."""
    ids = list(dict.fromkeys(int(r) for r in release_ids))
    counts = db.get_track_counts(ids)
    missing = [r for r in ids if r not in counts]
    for rid in missing[:fetch_limit]:
        try:
            counts[rid] = len(get_release(rid).tracks)
        except DiscogsError as exc:
            if "token" in str(exc) or "rate limit" in str(exc):
                raise  # affects every row; let the page stop asking
            log.warning("No track count for release %s: %s", rid, exc)
            counts[rid] = None
    return counts, [r for r in ids if r not in counts]
