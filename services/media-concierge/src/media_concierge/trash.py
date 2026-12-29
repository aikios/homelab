"""The trash: where deletes that no arr handles go (trash-cli, from this venv)."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path


def _run(tool: str, *args: str) -> str:
    """Output of a trash-cli tool; raises RuntimeError with its own words if it fails."""
    p = subprocess.run([str(Path(sys.executable).with_name(tool)), *args],
                       capture_output=True, text=True, timeout=600, check=False)
    if p.returncode != 0:
        raise RuntimeError(f"{tool} failed: {(p.stderr or p.stdout).strip()[-300:]}")
    return p.stdout.strip()


def put(path: str) -> None:
    _run("trash-put", path)


def empty(older_than_days: int | None = None, dry_run: bool = False) -> str:
    """Erase what's in the trash for good. Returns what a dry run would erase."""
    args = ["-f"] + (["--dry-run"] if dry_run else [])
    return _run("trash-empty", *args,
                *([str(older_than_days)] if older_than_days is not None else []))
