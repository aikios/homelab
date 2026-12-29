"""Which server a title is filed on.

The library spans two disks: this host's, and optionally a second server's, mounted over
NFS (`MEDIA_CONCIERGE_SECOND_*`; root SPEC.md "Media storage on two hosts"). This host is
preferred; the second takes over when a title would push this one under the free-space
floor, or when the owner names it. Downloads always land on this host first.

The second server can be off. Touching its mount then blocks until NFS gives up, so every
check goes through `free_bytes`, which returns None instead of hanging.
"""
from __future__ import annotations

import os
import shutil
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import CFG

GB = 1024 ** 3
PROBE_SECS = 12  # the automount gives up after 10
DOWNLOAD_SPARE = 2 * GB  # a download may use this disk below the floor, but not fill it


class StorageError(ValueError):
    """No server can take the title; the message is for the owner."""


class Offline(StorageError):
    """The one server that will do is off. Worth trying again once it's back."""

    def __init__(self, server: str, message: str = ""):
        super().__init__(message or f"{server} is offline")
        self.server = server


@dataclass(frozen=True)
class Location:
    name: str
    movies: str
    shows: str

    def root(self, kind: str) -> str:
        return self.movies if kind == "movie" else self.shows


def locations() -> list[Location]:
    """This host first, then the second server when one is configured."""
    out = [Location(CFG.server_name, CFG.media_movies, CFG.media_shows)]
    if CFG.second_name and CFG.second_movies and CFG.second_shows:
        out.append(Location(CFG.second_name, CFG.second_movies, CFG.second_shows))
    return out


def by_name(name: str) -> Location:
    locs = locations()
    for loc in locs:
        if loc.name.lower() == name.strip().lower():
            return loc
    raise StorageError(f"no server called {name!r}; there is {', '.join(x.name for x in locs)}")


def location_of(path: str, locs: list[Location] | None = None) -> Location | None:
    """The server a library path is on (by path only: works while it is off)."""
    p = Path(path)
    return next((loc for loc in locs or locations()
                 if any(Path(r) == p or Path(r) in p.parents for r in (loc.movies, loc.shows))),
                None)


def usage(loc: Location) -> Any:
    """Disk usage, or None when the server is off or its share isn't mounted."""
    got = []

    def probe() -> None:
        try:
            got.append(shutil.disk_usage(loc.movies))
        except OSError:
            pass

    t = threading.Thread(target=probe, daemon=True)
    t.start()
    t.join(PROBE_SECS)
    return got[0] if got else None


def free_bytes(loc: Location) -> int | None:
    u = usage(loc)
    return u.free if u else None


def offline(paths: list[str]) -> Location | None:
    """The first server these library paths are on that is off, if any."""
    locs = dict.fromkeys(loc for loc in map(location_of, paths) if loc)
    return next((loc for loc in locs if free_bytes(loc) is None), None)


def same_fs(a: str, b: str) -> bool:
    try:
        return os.stat(a).st_dev == os.stat(b).st_dev
    except OSError:
        return False


def check_download(size: float, pending: float = 0) -> None:
    """Every download lands on this host before it is filed anywhere. `pending`: bytes the
    downloads already running still have to write."""
    free = shutil.disk_usage(CFG.media_downloads).free
    if size + pending + DOWNLOAD_SPARE > free:
        raise StorageError(
            f"{size / GB:.1f} GB won't fit: downloads land on {CFG.server_name} first, which has "
            f"{free / GB:.1f} GB free"
            + (f" and {pending / GB:.1f} GB still downloading" if pending else ""))


def choose(kind: str, size: float = 0, want: str | None = None,
           src: str | None = None, pending: float = 0) -> Location:
    """The server to file `size` bytes on: `want` if named, else the first that keeps the
    floor free. `src` is a file already on disk; moving it within one disk costs nothing.
    `pending`: as for `check_download`; it counts against this host."""
    floor = CFG.min_free_gb * GB
    notes, costless = [], []
    for loc in [by_name(want)] if want else locations():
        free = free_bytes(loc)
        if free is None:
            if want:
                raise Offline(loc.name)
            notes.append(f"{loc.name} is offline")
            continue
        if loc.name == CFG.server_name:
            free -= pending
        need = 0 if src and same_fs(src, loc.root(kind)) else size
        if free - need >= floor:
            return loc
        if not need:
            costless.append(loc)
        notes.append(f"{loc.name} has {max(free, 0) / GB:.1f} GB to spare")
    if costless:  # under the floor, but filing it there takes no more room
        return costless[0]
    raise StorageError(f"no room for {size / GB:.1f} GB ({'; '.join(notes)}; "
                       f"{CFG.min_free_gb} GB is kept free)")


def home_of(kind: str, folder: str) -> Location | None:
    """The server that already holds this title's folder. Raises when that server is off:
    filing it elsewhere would split a show or duplicate a movie."""
    offline = []
    for loc in locations():
        if free_bytes(loc) is None:
            offline.append(loc)
            continue
        d = Path(loc.root(kind)) / folder
        if d.is_dir() and any(d.iterdir()):     # an empty one is a leftover
            return loc
    if offline:
        from .clients.jellyfin import Jellyfin
        try:
            items = Jellyfin().items(("Movie", "Series"))
        except Exception:  # noqa: BLE001 — can't tell; don't block the import
            return None
        for loc in offline:
            at = Path(loc.root(kind)) / folder
            if any(at == Path(i["Path"]) or at in Path(i["Path"]).parents
                   for i in items if i.get("Path")):
                raise Offline(loc.name, f"{folder} is on {loc.name}, which is offline")
    return None
