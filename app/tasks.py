import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

PENDING = "pending"
APPROVED = "approved"
PROCESSING = "processing"
DONE = "done"
ERROR = "error"
SKIPPED = "skipped"
DELETED = "deleted"

_ACTIVE_STATUSES = (PENDING, APPROVED, PROCESSING, ERROR)


@dataclass
class Task:
    id: str
    source: str
    dest_dir: str
    filename: str
    status: str = PENDING
    error: Optional[str] = None
    created_at: float = field(default_factory=time.time)
    # Embedded album art: True/False once checked, None while unknown.
    has_art: Optional[bool] = None
    # Source file mtime the has_art result was computed for.
    art_mtime: Optional[float] = None

    @property
    def move_only(self) -> bool:
        """Already an MP3: approving just moves it, nothing is converted."""
        return self.source.lower().endswith(".mp3")

    @property
    def output_name(self) -> str:
        return str(Path(self.filename).with_suffix(".mp3"))

    @property
    def will_move(self) -> bool:
        return str(Path(self.dest_dir) / self.filename) != self.source


class TaskStore:
    def __init__(self):
        self._tasks: dict[str, Task] = {}
        self._lock = threading.Lock()

    def add(self, source: str, dest_dir: str, filename: str) -> Task:
        with self._lock:
            for task in self._tasks.values():
                if task.source == source and task.status in _ACTIVE_STATUSES:
                    return task
            task = Task(id=uuid.uuid4().hex, source=source, dest_dir=dest_dir, filename=filename)
            self._tasks[task.id] = task
            return task

    def get(self, task_id: str) -> Optional[Task]:
        with self._lock:
            return self._tasks.get(task_id)

    def all(self) -> list[Task]:
        with self._lock:
            return sorted(self._tasks.values(), key=lambda t: t.created_at)

    def update(self, task_id: str, **fields) -> Optional[Task]:
        with self._lock:
            task = self._tasks.get(task_id)
            if not task:
                return None
            for key, value in fields.items():
                setattr(task, key, value)
            return task


store = TaskStore()
