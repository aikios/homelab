"""The one way titles leave the library. Every removal goes through here:

* housekeeping (every 6 h):  `run()`, i.e. watched movies past their grace period
* the bot's `remove` tool:   `run(title=..., kind=...)`
* `reclaim_space`:           `Remover.remove(targets)` with its own plan

The callers only choose *what* goes; `Remover` decides *how*:

1. A title the arr manages (its folder == ours) is deleted through the arr, entry
   included and without an import exclusion: a monitored entry with no file would be
   downloaded again. Anything else, or anything the arr left behind, is trashed.
   Nothing outside the movies/shows roots is ever trashed. A title on a server that is
   off (storage.py) is refused: the arr would drop its entry and the files would be back
   in Jellyfin with the server.
2. Wait for the files to be gone. The arrs answer first and delete in the background;
   a scan started in between sees the folder and keeps the title (2026-12-27: a removed
   show stayed in Jellyfin for 9 h, until the next scan).
3. If that was the last title in a library folder, leave a `.keep` in it: Jellyfin skips an
   empty folder. Scan, check Jellyfin dropped the title, and scan once more if it didn't.
4. Rebuild the library's card: Jellyfin draws it from one title's artwork and never
   redraws it, so it would keep showing a removed title.

By hand (no title = the housekeeping default):
    uv run --no-sync python -m media_concierge.removal [--dry-run] [TITLE --kind movie|show]
"""
from __future__ import annotations

import argparse
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import storage
from . import trash as trash_bin
from .clients.jellyfin import scan_until
from .titles import named

VIDEO_EXTS = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts", ".webm", ".wmv"}
FILES_WAIT_SECS = 20   # for an arr's background delete
POLL_SECS = 2


@dataclass(frozen=True)
class Target:
    kind: str                   # movie | show
    name: str
    path: str = ""              # movie: the video file; show: its folder
    year: int | None = None
    item_id: str | None = None  # Jellyfin's, None if it doesn't list the title
    arr_id: int | None = None   # Radarr/Sonarr's, None if it doesn't manage the title
    arr_path: str = ""          # the arr's folder

    @property
    def label(self) -> str:
        return f"{self.name} ({self.year})" if self.year else self.name


@dataclass(frozen=True)
class Result:
    target: Target
    ok: bool
    line: str


def trash_targets(path: str, root: str, kind: str = "movie") -> list[str]:
    """What to trash for a title no arr deletes. Show: its folder. Movie: its folder when
    that holds no other video, else the file and its same-stem sidecars."""
    p, r = Path(path).resolve(), Path(root).resolve()
    if r not in p.parents:
        raise ValueError(f"outside the {kind}s root: {path}")
    if kind == "show":
        return [str(p)]
    d = p.parent
    if d != r and not any(f.suffix.lower() in VIDEO_EXTS and f != p for f in d.iterdir()):
        return [str(d)]
    return sorted(str(f) for f in d.iterdir()
                  if f.is_file() and (f == p or f.name.startswith(p.stem + ".")))


class Remover:
    def __init__(self, jf: Any, radarr: Any, sonarr: Any, locs: list[storage.Location] | None = None,
                 trash: Callable[[str], None] = trash_bin.put,
                 sleep: Callable[[float], None] = time.sleep):
        self.jf = jf
        self.arrs = {"movie": radarr, "show": sonarr}
        self.locs = locs or storage.locations()     # this host first
        self.trash, self.sleep = trash, sleep

    @classmethod
    def live(cls) -> Remover:
        from .clients.arr import Radarr, Sonarr
        from .clients.jellyfin import Jellyfin
        return cls(Jellyfin(), Radarr(), Sonarr())

    # ---- choosing ----
    def target(self, kind: str, item: dict, entries: list[dict] | None = None) -> Target:
        """The Target for a Jellyfin item, paired with the arr entry that owns its folder."""
        path = item.get("Path") or ""
        # by name, not realpath: that would touch (and wait for) a server that is off
        folder = os.path.normpath(path if kind == "show" else os.path.dirname(path))
        entries = self.arrs[kind].list() if entries is None else entries
        e = next((e for e in entries if path and e.get("path")
                  and os.path.normpath(e["path"]) == folder), {})
        return Target(kind, item["Name"], path, item.get("ProductionYear"), item["Id"],
                      e.get("id"), e.get("path") or "")

    def find(self, title: str, kind: str) -> list[Target]:
        """Every library title called `title` ("Name" or "Name (Year)"), whether Jellyfin,
        the arr or both know it."""
        entries = self.arrs[kind].list()
        by_id = {e["id"]: e for e in entries}
        out, paired = [], set()
        for it in self.jf.items(("Movie",) if kind == "movie" else ("Series",)):
            t = self.target(kind, it, entries)
            e = by_id.get(t.arr_id)
            if named(title, t.name, t.year) or (e and named(title, e["title"], e.get("year"))):
                out.append(t)
                paired.add(t.arr_id)
        for e in entries:
            if e["id"] not in paired and named(title, e["title"], e.get("year")):
                path = e.get("path") or ""
                if kind == "movie":
                    path = (e.get("movieFile") or {}).get("path") or ""
                out.append(Target(kind, e["title"], path, e.get("year"), None,
                                  e["id"], e.get("path") or ""))
        return out

    # ---- removing ----
    def _wait_gone(self, path: str) -> None:
        for _ in range(FILES_WAIT_SECS // POLL_SECS):
            if not os.path.exists(path):
                return
            self.sleep(POLL_SECS)

    def _remove_one(self, t: Target, delete_files: bool) -> str:
        loc = storage.location_of(t.path or t.arr_path, self.locs)
        if delete_files and loc and storage.free_bytes(loc) is None:
            raise storage.Offline(loc.name, f"it is on {loc.name}, which is offline")
        if t.arr_id is not None:
            self.arrs[t.kind].delete(t.arr_id, delete_files=delete_files)
            via = "Radarr" if t.kind == "movie" else "Sonarr"
            if not delete_files:
                return f"removed from {via}, files kept: {t.name}"
            self._wait_gone(t.arr_path)
            if not t.path or not os.path.exists(t.path):
                return f"deleted via {via}: {t.name}"
        elif not delete_files:
            raise ValueError("no arr manages it, so there is nothing to remove but its files")
        # not the arr's, or the arr left the file behind (it didn't know about it)
        if loc is None:
            raise ValueError(f"outside the library: {t.path}")
        paths = trash_targets(t.path, loc.root(t.kind), t.kind)
        for p in paths:
            self.trash(p)
        return f"trashed: {t.name} ({', '.join(Path(p).name for p in paths)})"

    def remove(self, targets: list[Target], delete_files: bool = True
               ) -> tuple[list[Result], list[str]]:
        """Remove each target, then bring Jellyfin in line. Returns one Result per target
        and what happened on the Jellyfin side."""
        results = []
        for t in targets:
            try:
                results.append(Result(t, True, self._remove_one(t, delete_files)))
            except Exception as e:  # noqa: BLE001 — one title must not stop the rest
                results.append(Result(t, False, f"FAILED {t.name}: {e}"))
        gone = [r.target for r in results if r.ok]
        if not gone or not delete_files:
            return results, []
        try:
            return results, self._sync(gone)
        except Exception as e:  # noqa: BLE001 — the files are gone either way
            return results, [f"Jellyfin update failed: {e}"]

    def _keep_roots(self, gone: list[Target]) -> None:
        """Jellyfin takes an empty library folder for an unavailable one and keeps every
        title it had there (2026-12-29: the only show on the second server)."""
        for t in gone:
            loc = storage.location_of(t.path or t.arr_path, self.locs)
            root = Path(loc.root(t.kind)) if loc else None
            if root and root.is_dir() and not any(root.iterdir()):
                (root / ".keep").touch()

    def _sync(self, gone: list[Target]) -> list[str]:
        self._keep_roots(gone)
        names = {t.item_id: t.name for t in gone if t.item_id}

        def still_listed() -> set[str]:
            return names.keys() & {i["Id"] for i in self.jf.items()}

        left = set() if scan_until(self.jf, lambda: not still_listed(), self.sleep) \
            else still_listed()
        lines = [f"Jellyfin STILL lists {names[i]} after two scans" for i in sorted(left)]
        for kind in sorted({t.kind for t in gone if t.item_id not in left}):
            self.jf.rebuild_card(kind)
        return lines or ["Jellyfin: gone from the library, card rebuilt"]


def run(title: str | None = None, kind: str | None = None, delete_files: bool = True,
        dry_run: bool = False, remover: Remover | None = None) -> list[str]:
    """Remove one named title or, with no title, every watched movie past its grace
    period. Returns report lines."""
    rm = remover or Remover.live()
    if title is None:
        from .watched_cleanup import WatchedCleanup
        return WatchedCleanup().run(rm, dry_run=dry_run)
    if kind not in ("movie", "show"):
        raise ValueError('kind must be "movie" or "show"')
    found = rm.find(title, kind)
    if not found:
        return [f"no {kind} titled {title!r} in the library."]
    if len(found) > 1:
        return [f"{len(found)} {kind}s match {title!r}, nothing removed. Say which: "
                + "; ".join(f"{t.label} [{t.path or t.arr_path}]" for t in found)]
    if dry_run:
        return [f"would remove: {found[0].label} ({found[0].path or found[0].arr_path})"]
    results, notes = rm.remove(found, delete_files)
    return [r.line for r in results] + notes


def main() -> None:
    ap = argparse.ArgumentParser(description="Remove titles from the library.")
    ap.add_argument("title", nargs="?", help="default: watched movies past their grace period")
    ap.add_argument("--kind", choices=("movie", "show"))
    ap.add_argument("--keep-files", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    if (a.title is None) != (a.kind is None):
        ap.error("TITLE and --kind go together")
    if a.keep_files and a.title is None:
        ap.error("--keep-files needs a TITLE")
    print("\n".join(run(a.title, a.kind, not a.keep_files, a.dry_run) or ["nothing to do"]))


if __name__ == "__main__":
    main()
