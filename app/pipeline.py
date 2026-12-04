import logging
from pathlib import Path

from app import config, converter, tasks

log = logging.getLogger("musicmon.pipeline")


def propose_task(path: Path) -> None:
    """Wait for a file to stabilize, then queue it for review in the web UI."""
    if not path.exists():
        return
    if not converter.wait_until_stable(path):
        return

    dest_dir = path.parent
    if config.ORGANIZE_BY_ALBUM:
        album = converter.read_album_tag(path)
        if album:
            target_name = converter.sanitize_folder_name(album)
            if path.parent.name.strip().lower() != target_name.strip().lower():
                dest_dir = path.parent / target_name

    tasks.store.add(source=str(path), dest_dir=str(dest_dir), filename=path.name)
    log.info("Queued for review: %s -> %s/%s", path, dest_dir, path.name)
