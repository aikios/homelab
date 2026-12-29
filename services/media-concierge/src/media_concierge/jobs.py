"""Tiny persistent job tracker for long-running work (downloads, subtitle burns).

`intake.tick` (the bot's poller) works through the OPEN jobs and posts the outcome to the
channel they came from.
"""
from __future__ import annotations

import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

from homelab_core.state import JsonFile

from .config import CFG

JobKind = Literal["download", "burn", "import", "magnet"]
JobState = Literal["open", "done", "error"]

_STORE = JsonFile(CFG.state_dir / "jobs.json")


@dataclass
class Job:
    id: str
    kind: JobKind
    title: str
    channel_id: int
    state: JobState = "open"
    created: float = field(default_factory=time.time)
    updated: float = field(default_factory=time.time)
    detail: dict[str, Any] = field(default_factory=dict)
    last_report: str = ""


def create(kind: JobKind, title: str, channel_id: int, **detail: Any) -> Job:
    j = Job(id=uuid.uuid4().hex[:8], kind=kind, title=title, channel_id=channel_id, detail=detail)
    with _STORE.edit() as d:
        d[j.id] = asdict(j)
    return j


def update(job_id: str, *, state: JobState | None = None, last_report: str | None = None,
           **detail: Any) -> None:
    with _STORE.edit() as d:
        rec = d.get(job_id)
        if rec is None:
            return
        if state:
            rec["state"] = state
        if last_report is not None:
            rec["last_report"] = last_report
        rec["detail"].update(detail)
        rec["updated"] = time.time()


def get(job_id: str) -> Job | None:
    rec = _STORE.load().get(job_id)
    return Job(**rec) if rec else None


def open_jobs() -> list[Job]:
    return [Job(**r) for r in _STORE.load().values() if r["state"] == "open"]


def all_jobs() -> list[Job]:
    return [Job(**r) for r in sorted(_STORE.load().values(), key=lambda r: r["created"], reverse=True)]
