import logging
import signal
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from watchdog.observers import Observer

from app import config, lidarr, pipeline, web
from app.converter import convert_file
from app.watcher import FlacEventHandler

log = logging.getLogger("musicmon")

_seen = set()
_seen_lock = threading.Lock()


def _submit(scan_executor: ThreadPoolExecutor, convert_executor: ThreadPoolExecutor, path: Path):
    # Guard against duplicate events (e.g. a create + a rename) for the same path.
    key = str(path)
    with _seen_lock:
        if key in _seen:
            return
        _seen.add(key)

    def _run():
        try:
            if config.REQUIRE_APPROVAL:
                pipeline.propose_task(path)
            elif convert_file(path):
                lidarr.files_changed(path.parent)
        finally:
            with _seen_lock:
                _seen.discard(key)

    # Proposals are cheap (mostly waiting); only actual ffmpeg conversions
    # (the non-approval path) are bound by MAX_WORKERS via convert_executor.
    target = convert_executor if not config.REQUIRE_APPROVAL else scan_executor
    target.submit(_run)


def _initial_scan(scan_executor: ThreadPoolExecutor, convert_executor: ThreadPoolExecutor, root: Path):
    log.info("Scanning %s for existing .flac files...", root)
    count = 0
    for path in root.rglob("*.flac"):
        if path.is_file():
            count += 1
            _submit(scan_executor, convert_executor, path)
    log.info("Initial scan queued %d file(s)", count)


def main():
    logging.basicConfig(
        level=getattr(logging, config.LOG_LEVEL, logging.INFO),
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
    )

    root = Path(config.WATCH_DIR)
    if not root.is_dir():
        log.error("WATCH_DIR does not exist or is not a directory: %s", root)
        sys.exit(1)

    log.info(
        "musicmon starting | watch_dir=%s bitrate=%s delete_original=%s workers=%d "
        "require_approval=%s",
        root, config.MP3_BITRATE, config.DELETE_ORIGINAL, config.MAX_WORKERS,
        config.REQUIRE_APPROVAL,
    )

    # Scanning/proposing (stability waits + tag reads) is lightweight and kept
    # separate from the (CPU-bound, MAX_WORKERS-limited) ffmpeg conversions so
    # one pool can't starve the other.
    scan_executor = ThreadPoolExecutor(max_workers=max(2, config.MAX_WORKERS))
    convert_executor = ThreadPoolExecutor(max_workers=config.MAX_WORKERS)
    web.init(convert_executor)

    if config.SCAN_ON_START:
        _initial_scan(scan_executor, convert_executor, root)

    handler = FlacEventHandler(lambda p: _submit(scan_executor, convert_executor, p))
    observer = Observer()
    observer.schedule(handler, str(root), recursive=True)
    observer.start()

    if config.WEB_ENABLED:
        threading.Thread(target=web.run, daemon=True).start()

    stop = {"flag": False}

    def _handle_signal(signum, frame):
        log.info("Received signal %s, shutting down...", signum)
        stop["flag"] = True

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    try:
        while not stop["flag"]:
            time.sleep(1)
    finally:
        observer.stop()
        observer.join()
        scan_executor.shutdown(wait=True)
        convert_executor.shutdown(wait=True)
        log.info("Stopped.")


if __name__ == "__main__":
    main()
