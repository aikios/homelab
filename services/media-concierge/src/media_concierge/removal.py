"""The one way titles leave the library. Every removal goes through here:

* housekeeping (every 6 h):  `run()`, i.e. watched movies past their grace period
* the bot's `remove` tool:   `run(title=..., kind=...)`
* `reclaim_space`:           `Remover.remove(targets)` with its own plan

The callers only choose *what* goes; `Remover` decides *how*:

1. A title the arr manages (its folder == ours) is deleted through the arr, entry
   included and without an import exclusion: a monitored entry with no file would be
   downloaded again. Anything else, or anything the arr left behind, is trashed.
   Nothing outside the movies/shows roots is ever trashed.
2. Wait for the files to be gone. The arrs answer first and delete in the background;
   a scan started in between sees the folder and keeps the title (2026-12-27: a removed
   show stayed in Jellyfin for 9 h, until the next scan).
3. Scan, check Jellyfin dropped the title, and scan once more if it didn't.
4. Rebuild the library's card: Jellyfin draws it from one title's artwork and never
   redraws it, so it would keep showing a removed title.

By hand (no title = the housekeeping default):
    uv run --no-sync python -m media_concierge.removal [--dry-run] [TITLE --kind movie|show]
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import CFG

VIDEO_EXTS = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts", ".webm", ".wmv"}
FILES_WAIT_SECS = 20   # for an arr's background delete
SCAN_WAIT_SECS = 60    # per scan; a full one takes ~30 s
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


def _trash(path: str) -> None:
    subprocess.run([str(Path(sys.executable).with_name("trash-put")), path],
                   check=True, capture_output=True, timeout=600)


def _norm(s: str) -> str:
    """Titles differ in punctuation between Jellyfin and the arrs (Mega-Jail / Mega Jail)."""
    return "".join(c for c in s.casefold() if c.isalnum()) or s.casefold()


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
    def __init__(self, jf: Any, radarr: Any, sonarr: Any, roots: dict[str, str] | None = None,
                 trash: Callable[[str], None] = _trash,
                 sleep: Callable[[float], None] = time.sleep):
        self.jf = jf
        self.arrs = {"movie": radarr, "show": sonarr}
        self.roots = roots or {"movie": CFG.media_movies, "show": CFG.media_shows}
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
        folder = os.path.realpath(path if kind == "show" else os.path.dirname(path))
        entries = self.arrs[kind].list() if entries is None else entries
        e = next((e for e in entries if path and e.get("path")
                  and os.path.realpath(e["path"]) == folder), {})
        return Target(kind, item["Name"], path, item.get("ProductionYear"), item["Id"],
                      e.get("id"), e.get("path") or "")

    def find(self, title: str, kind: str) -> list[Target]:
        """Every library title called `title` ("Name" or "Name (Year)"), whether Jellyfin,
        the arr or both know it."""
        want = _norm(title)

        def named(name: str, year: int | None) -> bool:
            return want in (_norm(name), _norm(f"{name} ({year})"))

        entries = self.arrs[kind].list()
        by_id = {e["id"]: e for e in entries}
        out, paired = [], set()
        for it in self.jf.items(("Movie",) if kind == "movie" else ("Series",)):
            t = self.target(kind, it, entries)
            e = by_id.get(t.arr_id)
            if named(t.name, t.year) or (e and named(e["title"], e.get("year"))):
                out.append(t)
                paired.add(t.arr_id)
        for e in entries:
            if e["id"] not in paired and named(e["title"], e.get("year")):
                path = e.get("path") or ""
                if kind == "movie":
                    path = (e.get("movieFile") or {}).get("path") or ""
                out.append(Target(kind, e["title"], path, e.get("year"), None,
                                  e["id"], e.get("path") or ""))
        return out

    # ---- removing ----
    def _wait(self, done: Callable[[], bool], secs: float) -> bool:
        for _ in range(int(secs / POLL_SECS)):
            if done():
                return True
            self.sleep(POLL_SECS)
        return done()

    def _remove_one(self, t: Target, delete_files: bool) -> str:
        if t.arr_id is not None:
            self.arrs[t.kind].delete(t.arr_id, delete_files=delete_files)
            via = "Radarr" if t.kind == "movie" else "Sonarr"
            if not delete_files:
                return f"removed from {via}, files kept: {t.name}"
            self._wait(lambda: not os.path.exists(t.arr_path), FILES_WAIT_SECS)
            if not t.path or not os.path.exists(t.path):
                return f"deleted via {via}: {t.name}"
        elif not delete_files:
            raise ValueError("no arr manages it, so there is nothing to remove but its files")
        # not the arr's, or the arr left the file behind (it didn't know about it)
        paths = trash_targets(t.path, self.roots[t.kind], t.kind)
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

    def _sync(self, gone: list[Target]) -> list[str]:
        names = {t.item_id: t.name for t in gone if t.item_id}
        left: set[str] = set()
        for _ in range(2):
            self.jf.refresh()
            self.sleep(POLL_SECS)   # let the scan start before asking whether it's done
            self._wait(lambda: not self.jf.scanning(), SCAN_WAIT_SECS)
            left = names.keys() & {i["Id"] for i in self.jf.items()}
            if not left:
                break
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
