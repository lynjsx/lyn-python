"""In-memory TaskBoard store wired to Lyn LiveHub for the TaskBoard showcase app."""

from __future__ import annotations

import threading
from typing import Any

from lyn.runtime.live_hub import Live


class TaskBoardStore:
    _lock = threading.Lock()
    _seq = 4
    _tasks: list[dict[str, Any]] = [
        {"id": 1, "title": "Build Python AST JSX compiler for .lynpy", "column": "done", "priority": "high", "attachments": []},
        {"id": 2, "title": "Wire WSGI, ASGI, FastAPI, Flask & Django adapters", "column": "doing", "priority": "high", "attachments": []},
        {"id": 3, "title": "Drag cards across columns with zero custom JS", "column": "todo", "priority": "medium", "attachments": []},
        {"id": 4, "title": "Test multipart uploads with live progress bar", "column": "todo", "priority": "low", "attachments": []},
    ]

    @classmethod
    def all(cls) -> list[dict[str, Any]]:
        with cls._lock:
            return [dict(t) for t in cls._tasks]

    @classmethod
    def create(cls, title: str, priority: str = "medium") -> list[dict[str, Any]]:
        with cls._lock:
            cls._seq += 1
            item = {"id": cls._seq, "title": title, "column": "todo", "priority": priority, "attachments": []}
            cls._tasks.append(item)
            Live.notify("tasks", {"action": "create", "id": cls._seq})
            return [dict(t) for t in cls._tasks]

    @classmethod
    def move(cls, task_id: int, column: str) -> list[dict[str, Any]]:
        with cls._lock:
            for t in cls._tasks:
                if t["id"] == int(task_id):
                    t["column"] = column
                    break
            Live.notify("tasks", {"action": "move", "id": int(task_id), "column": column})
            return [dict(t) for t in cls._tasks]

    @classmethod
    def delete(cls, task_id: int) -> list[dict[str, Any]]:
        with cls._lock:
            cls._tasks = [t for t in cls._tasks if t["id"] != int(task_id)]
            Live.notify("tasks", {"action": "delete", "id": int(task_id)})
            return [dict(t) for t in cls._tasks]

    @classmethod
    def attach(cls, task_id: int, meta: dict[str, Any]) -> dict[str, Any] | None:
        with cls._lock:
            for t in cls._tasks:
                if t["id"] == int(task_id):
                    t["attachments"].append(meta)
                    Live.notify("tasks", {"action": "attach", "id": int(task_id)})
                    return dict(t)
            return None


Live.channel("tasks", lambda _user=None: True)
