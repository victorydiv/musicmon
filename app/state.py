import threading

# Paths the app itself just moved/created, so the watcher should not re-submit them.
_ignored = set()
_lock = threading.Lock()


def mark_ignored(path) -> None:
    with _lock:
        _ignored.add(str(path))


def consume_ignored(path) -> bool:
    key = str(path)
    with _lock:
        if key in _ignored:
            _ignored.discard(key)
            return True
        return False
