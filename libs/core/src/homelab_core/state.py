"""JSON state files: the one way services remember things between runs."""
from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any


class JsonFile:
    """One JSON file. A missing or unreadable file reads as `default()`; writes are atomic,
    so a reader (or a crash) never sees half a file. The lock covers threads of one process,
    not other processes."""

    def __init__(self, path: str | Path, default: Callable[[], Any] = dict):
        self.path = Path(path)
        self.default = default
        self._lock = threading.RLock()

    def load(self) -> Any:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return self.default()

    def save(self, data: Any) -> None:
        with self._lock:
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
            os.replace(tmp, self.path)

    @contextmanager
    def edit(self) -> Generator[Any, None, None]:
        """Load, let the caller change it in place, save. Nothing is saved on an error."""
        with self._lock:
            data = self.load()
            yield data
            self.save(data)
