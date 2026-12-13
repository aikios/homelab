"""Delete movies a few days after they first show as watched (2026-12-12).

The library disk is small (109 GB shared with downloads), so a watched movie
should not sit there forever. Rules:

* A movie is a candidate while the admin user has it Played, not a favorite,
  with no resume position, and no Jellyfin session is playing it.
* The clock is our own: the first housekeeping pass that sees a candidate records
  `first_seen` in `state/watched_cleanup.json`; it is deleted on the first pass
  at least GRACE (default 3 days) later. Jellyfin's LastPlayedDate can't be
  used: the TV client (tv-launcher's jellyfin.html) writes progress straight to
  /UserItems/{id}/UserData and never sends one.
* That TV client sets Played=true at 90% while the credits still roll, and it
  reports no playback session. A rewatch on it shows up only as a resume
  position on a Played item, which drops the movie from the candidates (and
  restarts its clock once it is Played with no position again).
* Unmarking or favoriting a movie in the grace window keeps it.
* Radarr-managed movies (Radarr's folder == the file's folder) are deleted
  through Radarr, entry included (no import exclusion, so they can be requested
  again): a monitored entry with no file would be downloaded again. Anything
  else under the movies root is trashed (its own folder, or the file and its
  same-stem sidecars when it sits loose in the root); the 6-hourly pass then
  empties the trash. Nothing outside the movies root is ever touched.

Runs from `housekeeping.main` (every 6 h). By hand:
    uv run --no-sync python -m media_concierge.watched_cleanup [--dry-run]
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .config import CFG

GRACE_SECS = float(os.getenv("MEDIA_CONCIERGE_WATCHED_GRACE_DAYS", "3")) * 86400
VIDEO_EXTS = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts", ".webm", ".wmv"}
_STATE = CFG.state_dir / "watched_cleanup.json"


def _trash(path: str) -> None:
    subprocess.run([str(Path(sys.executable).with_name("trash-put")), path],
                   check=True, capture_output=True, timeout=600)


def candidates(movies: list[dict], playing: set[str]) -> dict[str, dict]:
    """id -> movie for every movie that currently counts as watched and idle."""
    out = {}
    for m in movies:
        ud = m.get("UserData") or {}
        if (ud.get("Played") and not ud.get("IsFavorite")
                and not ud.get("PlaybackPositionTicks") and m["Id"] not in playing
                and m.get("Path")):
            out[m["Id"]] = m
    return out


def trash_targets(path: str, root: str) -> list[str]:
    """What to trash for a movie Radarr doesn't manage: its folder when the folder
    holds no other video, else the file and its same-stem sidecars."""
    p, r = Path(path).resolve(), Path(root).resolve()
    if r not in p.parents:
        raise ValueError(f"outside the movies root: {path}")
    d = p.parent
    if d != r and not any(f.suffix.lower() in VIDEO_EXTS and f != p for f in d.iterdir()):
        return [str(d)]
    return sorted(str(f) for f in d.iterdir()
                  if f.is_file() and (f == p or f.name.startswith(p.stem + ".")))


class WatchedCleanup:
    def __init__(self, path: Path = _STATE, grace: float = GRACE_SECS,
                 root: str | None = None):
        self.path, self.grace = path, grace
        self.root = root or CFG.media_movies

    def _load(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}

    def _delete(self, m: dict, radarr: Any, trash: Callable[[str], None]) -> str:
        path = m["Path"]
        folder = str(Path(path).parent.resolve())
        rm = next((r for r in radarr.list()
                   if r.get("path") and str(Path(r["path"]).resolve()) == folder), None)
        if rm:
            radarr.delete(rm["id"], delete_files=True)
            if not os.path.exists(path):
                return f"deleted via Radarr: {m['Name']}"
        # not Radarr's, or Radarr left the file behind (it didn't know about it)
        targets = trash_targets(path, self.root)
        for t in targets:
            trash(t)
        return f"trashed: {m['Name']} ({', '.join(Path(t).name for t in targets)})"

    def run(self, jf: Any, radarr: Any, now: float | None = None, dry_run: bool = False,
            trash: Callable[[str], None] = _trash) -> list[str]:
        now = time.time() if now is None else now
        state = self._load()
        cands = candidates(jf.movies_userdata(), jf.now_playing_ids())
        keep: dict[str, dict] = {}
        lines = []
        deleted = 0
        for iid, m in cands.items():
            first = state.get(iid, {}).get("first_seen", now)
            left = self.grace - (now - first)
            if left > 0:
                keep[iid] = {"first_seen": first, "name": m["Name"], "path": m["Path"]}
                if iid not in state:
                    lines.append(f"watched: {m['Name']} (deleting in {self.grace / 86400:g} d)")
                continue
            if dry_run:
                lines.append(f"would delete: {m['Name']} ({m['Path']})")
                continue
            try:
                lines.append(self._delete(m, radarr, trash))
                deleted += 1
            except Exception as e:  # noqa: BLE001 — one movie must not stop the rest
                keep[iid] = {"first_seen": first, "name": m["Name"], "path": m["Path"]}
                lines.append(f"FAILED {m['Name']}: {e}")
        for iid in state.keys() - cands.keys():
            lines.append(f"kept (no longer watched/idle): {state[iid].get('name')}")
        if not dry_run:
            self.path.write_text(json.dumps(keep, indent=1))
            if deleted:
                jf.refresh()
        return lines


def main() -> None:
    from .clients.arr import Radarr
    from .clients.jellyfin import Jellyfin
    dry = "--dry-run" in sys.argv[1:]
    for line in WatchedCleanup().run(Jellyfin(), Radarr(), dry_run=dry) or ["nothing to do"]:
        print(line)


if __name__ == "__main__":
    main()
