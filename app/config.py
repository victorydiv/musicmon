import os


def _bool_env(name: str, default: bool) -> bool:
    val = os.environ.get(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


# Root folder to watch recursively for FLAC files.
WATCH_DIR = os.environ.get("WATCH_DIR", "/music")

# Target MP3 bitrate passed to ffmpeg's -b:a flag.
MP3_BITRATE = os.environ.get("MP3_BITRATE", "320k")

# MP3s below this many kbps are flagged as low bitrate in the Library tab.
MIN_BITRATE = int(os.environ.get("MIN_BITRATE", "320"))

# Delete the source FLAC after a successful conversion.
DELETE_ORIGINAL = _bool_env("DELETE_ORIGINAL", True)

# Skip conversion if a same-named .mp3 already exists next to the .flac.
OVERWRITE_EXISTING = _bool_env("OVERWRITE_EXISTING", False)

# A file must report an unchanged size for this many seconds before it is
# considered "fully written" and safe to convert (guards against processing
# files that are still being copied/downloaded into the watch folder).
STABILITY_SECONDS = float(os.environ.get("STABILITY_SECONDS", "5"))

# How often to poll a candidate file's size while waiting for it to settle.
STABILITY_POLL_INTERVAL = float(os.environ.get("STABILITY_POLL_INTERVAL", "1"))

# Maximum time to wait for a file to become stable before giving up on it.
STABILITY_TIMEOUT = float(os.environ.get("STABILITY_TIMEOUT", "3600"))

# Number of conversions to run concurrently.
MAX_WORKERS = int(os.environ.get("MAX_WORKERS", "2"))

# Whether to walk WATCH_DIR for pre-existing .flac files on startup.
SCAN_ON_START = _bool_env("SCAN_ON_START", True)

# Move a file into a sibling folder named after its ALBUM tag if it isn't
# already sitting in a correctly-named album folder.
ORGANIZE_BY_ALBUM = _bool_env("ORGANIZE_BY_ALBUM", True)

# Require approval (via the web UI) before any encode/move happens.
REQUIRE_APPROVAL = _bool_env("REQUIRE_APPROVAL", True)

# Web UI for reviewing/approving pending work.
WEB_ENABLED = _bool_env("WEB_ENABLED", True)
WEB_HOST = os.environ.get("WEB_HOST", "0.0.0.0")
WEB_PORT = int(os.environ.get("WEB_PORT", "8080"))

LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()

# Personal access token for Discogs lookups (Discogs > Settings > Developers).
# The "Look up on Discogs" button is hidden when this is empty.
DISCOGS_TOKEN = os.environ.get("DISCOGS_TOKEN", "").strip()

# Lidarr, for "Find better copy" on low-bitrate albums in the Library tab.
# The button is hidden unless both the URL and API key are set.
LIDARR_URL = os.environ.get("LIDARR_URL", "").strip().rstrip("/")
LIDARR_API_KEY = os.environ.get("LIDARR_API_KEY", "").strip()
# Set to false if Lidarr uses HTTPS with a self-signed certificate.
LIDARR_VERIFY_SSL = _bool_env("LIDARR_VERIFY_SSL", True)

# Navidrome, for the "Rescan Navidrome" button (hidden unless both are set).
# The API key must belong to an admin user; needs Navidrome 0.65+.
NAVIDROME_URL = os.environ.get("NAVIDROME_URL", "").strip().rstrip("/")
NAVIDROME_API_KEY = os.environ.get("NAVIDROME_API_KEY", "").strip()

# Where musicmon keeps its database (library index, Discogs track counts).
# Mount a folder here so the library doesn't need a full re-read on restart.
DATA_DIR = os.environ.get("DATA_DIR", "/config")
