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
* This module only decides *which* movies go. Deleting them and updating Jellyfin is
  `removal.Remover`, shared with the bot's `remove` tool. The 6-hourly pass then
  empties the trash.

Runs from `housekeeping.main` (every 6 h) as `removal.run()`. By hand:
    uv run --no-sync python -m media_concierge.removal [--dry-run]
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from .config import CFG
from .removal import Remover

GRACE_SECS = float(os.getenv("MEDIA_CONCIERGE_WATCHED_GRACE_DAYS", "3")) * 86400
_STATE = CFG.state_dir / "watched_cleanup.json"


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


class WatchedCleanup:
    def __init__(self, path: Path = _STATE, grace: float = GRACE_SECS):
        self.path, self.grace = path, grace

    def _load(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}

    def run(self, remover: Remover, now: float | None = None,
            dry_run: bool = False) -> list[str]:
        now = time.time() if now is None else now
        jf = remover.jf
        state = self._load()
        cands = candidates(jf.movies_userdata(), jf.now_playing_ids())
        keep: dict[str, dict] = {}
        lines = []
        due = []
        for iid, m in cands.items():
            first = state.get(iid, {}).get("first_seen", now)
            keep[iid] = {"first_seen": first, "name": m["Name"], "path": m["Path"]}
            if self.grace - (now - first) > 0:
                if iid not in state:
                    lines.append(f"watched: {m['Name']} (deleting in {self.grace / 86400:g} d)")
            elif dry_run:
                lines.append(f"would delete: {m['Name']} ({m['Path']})")
            else:
                due.append(m)
        if due:
            entries = remover.arrs["movie"].list()
            results, notes = remover.remove([remover.target("movie", m, entries) for m in due])
            for r in results:
                lines.append(r.line)
                if r.ok:
                    keep.pop(r.target.item_id or "", None)
            lines += notes
        for iid in state.keys() - cands.keys():
            lines.append(f"kept (no longer watched/idle): {state[iid].get('name')}")
        if not dry_run:
            self.path.write_text(json.dumps(keep, indent=1))
        return lines
