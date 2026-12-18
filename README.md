<p align="center"><img src="app/static/logo.svg" width="128" alt="musicmon logo"></p>

# musicmon

Watches a music folder (recursively) for FLAC files and transcodes each one
to a 320kbps MP3 in place, deleting the original FLAC afterwards. Designed to
sit alongside an *arr stack (Lidarr, etc.) so lossless downloads get
converted down to a more space-efficient format automatically.

## How it works

- On startup, recursively scans `WATCH_DIR` for existing `.flac` files and
  queues them for conversion.
- Then watches the folder tree for new/moved-in `.flac` files using
  `watchdog` (inotify).
- Before converting, waits until a file's size stops changing for
  `STABILITY_SECONDS` seconds, so partially-written/copied files aren't
  processed prematurely.
- By default (`REQUIRE_APPROVAL=true`), nothing is moved or converted
  automatically. Instead, each stabilized file is queued as a pending task
  with a proposed destination folder (based on its `ALBUM` tag) and shown in
  a web UI, where you can edit the folder/filename and approve, retry, or
  skip it. Set `REQUIRE_APPROVAL=false` to fall back to fully-automatic
  processing (organize + convert immediately, no UI interaction needed).
- Pending albums in the web UI show whether every track has embedded album
  art (which carries over into the MP3): a thumbnail when all tracks have it,
  a red "!" plus "missing on X of Y" when only some do, and a red X when none
  do. Tracks without art are flagged individually, and a loose cover image in
  the folder is mentioned so you know you can embed it. Checks run in the
  background and re-run whenever a file changes, so the warning clears once
  you fix the tags.
- Converts with `ffmpeg` (`libmp3lame`, 320kbps by default), preserving tags
  and embedded cover art, writes to a `.part` file, then atomically renames
  it to `<name>.mp3` next to the original.
- Deletes the source `.flac` once the MP3 is confirmed written (disable with
  `DELETE_ORIGINAL=false` to keep both).

## Quick start

1. Edit `docker-compose.yml` and point the volume at your music library:
   ```yaml
   volumes:
     - /path/to/your/music:/music
     - ./config:/config
   ```
   `/config` holds a small database (the Library tab's index and Discogs
   track counts), so restarts don't have to re-read every file's tags.
2. Pick a host port for the web UI (left side of the `ports:` mapping):
   ```yaml
   ports:
     - "8080:8080"
   ```
3. Pull and run (the image is built by GitHub Actions on every push to
   `main` and published to `ghcr.io/victorydiv/musicmon`):
   ```sh
   docker compose pull && docker compose up -d
   ```
   Run the same command again later to update to the newest build.
4. Open `http://<nas-ip>:<port>` to review and approve pending conversions,
   and check logs:
   ```sh
   docker compose logs -f
   ```

## Library tab

The **Library** tab finds files in your music folder that need tag work. You
can check any of: missing album art, filename doesn't match title, and missing
title, artist, album, track number or year, MP3s loose in an artist folder,
and MP3s with a bitrate below `MIN_BITRATE` (320k). Then match **any** or **all**
of them, optionally narrowed by folder, album or artist text.

You can also limit results by **year** range, **track count** range,
**genre** and **format** (MP3 or FLAC). These look at the album as a whole: its year is the
one most of its files have, and its track count is the number of files in the
folder. Albums with no year tag are left out while a year limit is set.

**Missing tracks** finds incomplete albums from gaps in the track numbers and
the track total in the tags (`3/12`), and lists which numbers are missing.
Folders with unnumbered files or a mix of albums are skipped, and a disc
that's missing entirely isn't noticed.

**Sorting:** use *Sort albums by* to order all the results; click the same one
again to reverse it. Inside an album, and in the Discogs release lists, click
a column header to sort that table.

**Show albums** picks what's listed: albums *with* the checked problems,
albums *without any* of them (all problems checked = albums that are
completely clean), or all albums. Results are 50 albums per page, with
First / Previous / page numbers / Next / Last buttons and a "go to page" box.

- **Grouped by album:** results are grouped by folder, with the art (or a
  red ✕), how many files are flagged, and a count per problem. Expand an
  album to see the flagged files and their current tags.
- **Match with Discogs** uses the same release picker and track matching as
  the Queue, and writes ID3 tags straight into the MP3s (or FLAC tags into
  FLACs). It can also rename the files to `01 - Title.mp3`.
- **Scanning:** the library is scanned in the background at startup. After
  that only changed files are re-read, so **Rescan** is quick. The index is
  saved in `/config/musicmon.db`, so after a restart results show up straight
  away and only new or changed files are read again. Newly converted files
  and files you tag here are picked up right away.
- **Queue files are excluded:** files still in the Queue tab are left out of
  the Library tab.

## Extended tags

In the Library tab, **Extended tags** shows every tag field in a file, like
Mp3tag's Alt+T window, so you can change, add or remove any of them.

- **At the top of an album**, changes apply to every song in that folder, even
  ones not listed because they have no problems. Fields that differ between
  songs show `< keep >` and stay as they are unless you type a value or remove
  them.
- **Next to a song**, changes apply to that song only.
- To give a field several values, add it again with the same name.
- Only the fields you change are written. There is no undo. Album art and other
  non-text data are left alone and can't be edited here.
- MP3s and FLACs use the same names (`ALBUMARTIST`, `COMPOSER`, `BPM`, ...).
  Names without a standard ID3 frame are stored as custom (`TXXX`) fields.
- Songs still in the Queue tab aren't included.

## Deleting files

Files have a **Delete** button in the Library tab (expand the album) and a
**Delete file** button in the Queue tab. To delete several at once, tick them
in the album's file list (the box in the header ticks them all) and click
**Delete selected** at the top of the album. After you confirm, files are
removed permanently; there is no recycle bin. Folders and cover images are
left alone. If Lidarr monitors the album, it may download the track again.

Albums with problems only list the affected files. To see every file, choose
*all albums* and untick all the problems.

## Rescanning Navidrome

With `NAVIDROME_URL` and `NAVIDROME_API_KEY` set, a **Rescan Navidrome**
button appears at the top of every page. It starts a normal (quick) library
scan and shows progress. It needs Navidrome 0.65 or later, and the API key
must belong to an admin user.

## Replacing low-bitrate albums with Lidarr

With `LIDARR_URL` and `LIDARR_API_KEY` set, albums in the Library tab that
have MP3s below `MIN_BITRATE` get a **Find better copy in Lidarr** button. It
starts an album search in Lidarr and shows the outcome. Lidarr picks the
release, downloads it and replaces the old files.

Lidarr only replaces files if the artist's quality profile lets it:

- **Upgrades Allowed** must be on, with **Upgrade Until** set to MP3-320. A
  lossless cutoff can make Lidarr re-download albums again and again, because
  musicmon turns each FLAC into an MP3.
- **To replace VBR files**, MP3-320 must rank above them. Lidarr groups
  MP3-VBR-V0 and MP3-320 together as equals by default; use *Edit Groups* in
  the profile to move MP3-320 out and above.

If the profile would block a replacement, the button says why instead of
searching. If Lidarr's records don't match the files on disk (e.g. they were
converted or renamed since), it rescans the artist's folder first.

musicmon also asks Lidarr to rescan an artist after converting, moving or
renaming their files, about 30 seconds after the last change. The artist has
to be in Lidarr already. Deleting files or editing tags doesn't trigger a rescan.

## Loose MP3s in artist folders

MP3s sitting directly in an artist's folder instead of an album folder are
found by the library scan (at startup and on **Rescan**) and added to
**Pending review** in the Queue tab, marked *Move only*. You can edit, approve
or skip them like FLACs; approving moves the file without re-encoding it.

- **Destination:** the album folder already holding that album under the
  artist (e.g. `Album (2001)`), otherwise a new folder named after the `ALBUM`
  tag. Existing files are never overwritten.
- **What counts as an artist folder:** one named after the files' artist or
  album artist, or a top-level folder that has album folders inside it.
- **No album tag:** these can't be placed, so they stay in the Library tab
  under the *Loose in artist folder* problem. Once tagged from Discogs there,
  they're added to the queue.
- MP3 moves always need approval, even with `REQUIRE_APPROVAL=false`. Set
  `ORGANIZE_BY_ALBUM=false` to turn this off.

## Tagging from Discogs

Pending albums have a **Look up on Discogs** button (shown once
`DISCOGS_TOKEN` is set), similar to Mp3tag's Discogs tag source:

1. **Get a token:** on Discogs go to Settings → Developers → *Generate new
   token*, and put it in `DISCOGS_TOKEN` in `docker-compose.yml`.
2. **Pick the release:** the search is pre-filled from the album's current
   tags. Every matching release is listed with year, country, format, label
   and catalogue number, plus its track count (filled in as the page loads
   and remembered afterwards); releases with the same number of tracks as
   your files are highlighted with a ✓. **All versions** lists every pressing of an album,
   and you can also paste a Discogs release URL or ID. Nothing is chosen
   automatically.
3. **Match tracks:** each file is matched to a Discogs track by title and
   length, so files with wrong track numbers still land on the right track.
   You can re-match by title, length, current track number or filename order,
   or fix individual rows with the dropdown or the ▲/▼ buttons. Length
   mismatches, two files assigned to the same track, and track-count
   differences are flagged.
4. **Write the tags:** writes title, artist, album, album artist, track/disc
   number and totals, year, genre (Discogs genres), label and catalogue number
   into the FLACs. The Discogs cover is embedded only in files that have no
   art. The proposed folder and filename (`01 - Title.flac`) are updated, and
   nothing is moved or converted until you approve. The MP3s inherit all of
   it.

## Configuration (environment variables)

| Variable | Default | Description |
|---|---|---|
| `WATCH_DIR` | `/music` | Folder to watch recursively (mount your library here). |
| `MP3_BITRATE` | `320k` | Passed to ffmpeg's `-b:a`. |
| `MIN_BITRATE` | `320` | MP3s below this many kbps are flagged as low bitrate in the Library tab (VBR files are judged by their average). |
| `DELETE_ORIGINAL` | `true` | Delete the source `.flac` after a successful conversion. |
| `OVERWRITE_EXISTING` | `false` | Overwrite an existing same-named `.mp3` instead of skipping. |
| `STABILITY_SECONDS` | `5` | Seconds a file's size must stay unchanged before it's considered fully written. |
| `STABILITY_POLL_INTERVAL` | `1` | Polling interval (seconds) while waiting for stability. |
| `STABILITY_TIMEOUT` | `3600` | Give up waiting for stability after this many seconds. |
| `MAX_WORKERS` | `2` | Number of concurrent ffmpeg conversions. |
| `SCAN_ON_START` | `true` | Scan `WATCH_DIR` for pre-existing `.flac` files on startup. |
| `ORGANIZE_BY_ALBUM` | `true` | Move files into a sibling folder named after their `ALBUM` tag if not already organized that way. Lidarr's `Album (2001)` folders, and disc folders like `CD 01` inside them, count as organized. |
| `REQUIRE_APPROVAL` | `true` | Queue proposed work for review/approval in the web UI instead of processing automatically. |
| `WEB_ENABLED` | `true` | Enable the web UI. |
| `WEB_PORT` | `8080` | Port the web UI listens on inside the container (map it with `ports:` in compose). |
| `PUID` / `PGID` | `1000` / `1000` | Run as this uid/gid so created/deleted files match your host user's permissions. |
| `LOG_LEVEL` | `INFO` | Python logging level. |
| `DISCOGS_TOKEN` | _(empty)_ | Discogs personal access token; enables "Look up on Discogs" for pending albums. |
| `LIDARR_URL` | _(empty)_ | Lidarr's address, e.g. `http://lidarr:8686` (include the URL base if you use one). |
| `LIDARR_API_KEY` | _(empty)_ | Lidarr API key (Settings → General); enables "Find better copy in Lidarr" and automatic rescans after files change. |
| `LIDARR_VERIFY_SSL` | `true` | Set to `false` if Lidarr uses HTTPS with a self-signed certificate. |
| `NAVIDROME_URL` | _(empty)_ | Navidrome's address, e.g. `http://navidrome:4533` (include the base URL path if you use one). |
| `NAVIDROME_API_KEY` | _(empty)_ | API key of a Navidrome admin user; enables "Rescan Navidrome". |
| `DATA_DIR` | `/config` | Where the database lives (library index, Discogs track counts). Mount a folder here to keep it across restarts. |

## Web UI

With `REQUIRE_APPROVAL=true` (default), new/pre-existing FLACs show up under
"Pending review" with an editable destination folder and filename. Approve
queues the move + conversion; Skip leaves the file untouched. Failed tasks
appear under "Needs attention" with the same editable fields so you can fix
a path and retry.

The built-in server has no authentication, so only expose it on a trusted
LAN or behind your own reverse proxy/auth layer.

## Notes

- Set `PUID`/`PGID` to match the user that owns your media library so the
  container can read/write/delete files and the resulting MP3s keep sane
  ownership.
- If you use Beets or another program that tracks exact file paths, trigger a
  library rescan after conversion (e.g. a scheduled rescan task) so it picks up
  the `.mp3` in place of the `.flac`. Lidarr is told automatically when
  `LIDARR_URL` and `LIDARR_API_KEY` are set.
- Conversion preserves metadata tags and a single embedded cover image (if
  present) via ffmpeg's stream mapping.

## Running without Docker

```sh
pip install -r requirements.txt
# ffmpeg must be installed and on PATH
WATCH_DIR=/path/to/music python -m app.main
```
