"""Disk reporting + reclaim planning, per server (storage.py)."""
from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path

from . import storage
from .clients.jellyfin import Jellyfin
from .config import CFG
from .removal import Remover

GB = 1024 ** 3


@dataclass
class TitleSize:
    kind: str          # movie | show
    title: str
    year: int | None
    path: str
    bytes: int
    played: bool
    added_ts: float
    item_id: str
    server: str = ""
    favorite: bool = False


def _du(path: str) -> int:
    p = Path(path)
    if not p.exists():
        return 0
    if p.is_file():
        try:
            return p.stat().st_size
        except OSError:
            return 0
    total = 0
    for f in p.rglob("*"):
        try:
            if f.is_file():
                total += f.stat().st_size
        except OSError:
            pass
    return total


def free_gb() -> float:
    return shutil.disk_usage(CFG.media_movies).free / GB


def df(loc: storage.Location) -> dict | None:
    """Disk usage of a server; None when it is offline."""
    u = storage.usage(loc)
    if u is None:
        return None
    return {"total_gb": round(u.total / GB, 1), "used_gb": round(u.used / GB, 1),
            "free_gb": round(u.free / GB, 1), "pct_used": round(100 * u.used / u.total, 1)}


def inventory_sizes() -> list[TitleSize]:
    """Every library title with on-disk size (0 while its server is off) + played state,
    from Jellyfin metadata."""
    online = {x.name for x in storage.locations() if storage.free_bytes(x) is not None}
    jf = Jellyfin()
    played = jf.played_map()
    out: list[TitleSize] = []
    for it in jf.items(("Movie", "Series")):
        path = it.get("Path") or ""
        if not path:
            continue
        kind = "movie" if it["Type"] == "Movie" else "show"
        # played: movie -> its own; show -> all episodes played
        if kind == "movie":
            is_played = played.get(it["Id"], False)
        else:
            is_played = False
        added = it.get("DateCreated", "")
        added_ts = 0.0
        try:
            from datetime import datetime
            added_ts = datetime.fromisoformat(added.replace("Z", "+00:00")).timestamp()
        except Exception:
            pass
        loc = storage.location_of(path)
        size = _du(path) if loc is None or loc.name in online else 0
        out.append(TitleSize(kind, it["Name"], it.get("ProductionYear"), path,
                             size, is_played, added_ts, it["Id"], loc.name if loc else "",
                             bool((it.get("UserData") or {}).get("IsFavorite"))))
    return out


def reclaim_plan(target_gb: float | None = None, server: str | None = None) -> dict:
    """Ordered list of deletions to reach target free space on one server (default: this
    host): played first, then oldest. Only titles on that server count (deleting one from
    the other frees nothing here), and favorites are never picked."""
    loc = storage.by_name(server) if server else storage.locations()[0]
    free = storage.free_bytes(loc)
    if free is None:
        raise storage.Offline(loc.name)
    target = target_gb if target_gb is not None else CFG.min_free_gb
    cur = free / GB
    need = max(0.0, target - cur)
    items = [t for t in inventory_sizes() if t.server == loc.name and not t.favorite]
    # rank: played before unplayed; within each, oldest added first, largest as tiebreak
    items.sort(key=lambda t: (not t.played, t.added_ts, -t.bytes))
    plan, freed = [], 0.0
    for t in items:
        if freed >= need:
            break
        plan.append({"id": t.item_id, "kind": t.kind, "title": t.title, "year": t.year,
                     "gb": round(t.bytes / GB, 2), "played": t.played, "path": t.path})
        freed += t.bytes / GB
    return {"server": loc.name, "free_gb": round(cur, 1), "target_gb": target, "need_gb": round(need, 1),
            "would_free_gb": round(freed, 1), "plan": plan,
            "enough": freed >= need or need == 0}


def execute_reclaim(titles: list[dict]) -> list[str]:
    """Remove the planned titles (`removal.Remover`). Returns log lines."""
    rm = Remover.live()
    entries = {kind: rm.arrs[kind].list() for kind in {t["kind"] for t in titles}}
    results, notes = rm.remove([
        rm.target(t["kind"], {"Id": t["id"], "Name": t["title"], "Path": t["path"],
                              "ProductionYear": t["year"]}, entries[t["kind"]])
        for t in titles])
    return [r.line for r in results] + notes
