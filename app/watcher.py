import logging
from pathlib import Path

from watchdog.events import FileSystemEventHandler

from app import state

log = logging.getLogger("musicmon.watcher")


def _is_flac(path: str) -> bool:
    return path.lower().endswith(".flac")


class FlacEventHandler(FileSystemEventHandler):
    """Submits newly created/moved .flac files to the executor for conversion."""

    def __init__(self, submit_fn):
        super().__init__()
        self._submit = submit_fn

    def on_created(self, event):
        if event.is_directory or not _is_flac(event.src_path):
            return
        if state.consume_ignored(event.src_path):
            return
        log.debug("Detected new file: %s", event.src_path)
        self._submit(Path(event.src_path))

    def on_moved(self, event):
        if event.is_directory or not _is_flac(event.dest_path):
            return
        if state.consume_ignored(event.dest_path):
            return
        log.debug("Detected moved-in file: %s", event.dest_path)
        self._submit(Path(event.dest_path))
