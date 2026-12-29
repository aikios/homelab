"""Jellyfin API client — library inventory, targeted/full rescan, delete, played state."""
from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

import httpx

from ..config import CFG


class JellyfinError(RuntimeError):
    pass


class Jellyfin:
    def __init__(self):
        self._c = httpx.Client(
            base_url=CFG.jellyfin_url.rstrip("/"),
            headers={"X-Emby-Token": CFG.jellyfin_key},
            timeout=60.0,
        )
        self._uid: str | None = None

    def _j(self, method: str, path: str, **kw) -> Any:
        r = self._c.request(method, path, **kw)
        if r.status_code >= 400:
            raise JellyfinError(f"{method} {path} -> {r.status_code}: {r.text[:200]}")
        return r.json() if r.content else None

    def info(self) -> dict:
        return self._j("GET", "/System/Info")

    def admin_user_id(self) -> str:
        if self._uid:
            return self._uid
        users = self._j("GET", "/Users")
        admin = next((u for u in users if u.get("Policy", {}).get("IsAdministrator")), users[0])
        self._uid = admin["Id"]
        return self._uid

    def items(self, kinds: tuple[str, ...] = ("Movie", "Series")) -> list[dict]:
        uid = self.admin_user_id()
        out = self._j("GET", "/Items", params={
            "userId": uid,
            "Recursive": "true",
            "IncludeItemTypes": ",".join(kinds),
            # not MediaSources: Jellyfin then looks at every file, which took 75 s for one
            # title on a second server that was off
            "Fields": "Path,ProductionYear,DateCreated",
            "SortBy": "SortName",
        })
        return out.get("Items", [])

    def played_map(self) -> dict[str, bool]:
        """item id -> whether the admin user has played it."""
        uid = self.admin_user_id()
        out = self._j("GET", "/Items", params={
            "userId": uid, "Recursive": "true",
            "IncludeItemTypes": "Movie,Episode",
            "Fields": "UserData",
        })
        m: dict[str, bool] = {}
        for it in out.get("Items", []):
            m[it["Id"]] = bool(it.get("UserData", {}).get("Played"))
        return m

    def movies_userdata(self) -> list[dict]:
        """Every movie with Path and the admin user's UserData."""
        out = self._j("GET", "/Items", params={
            "userId": self.admin_user_id(), "Recursive": "true",
            "IncludeItemTypes": "Movie", "Fields": "Path", "enableUserData": "true",
        })
        return out.get("Items", [])

    def now_playing_ids(self) -> set[str]:
        """Items some client reports playing (stock clients; the TV page reports none)."""
        return {s["NowPlayingItem"]["Id"] for s in self._j("GET", "/Sessions")
                if s.get("NowPlayingItem")}

    def ids_by_path(self) -> dict[str, str]:
        """file path -> item id, for every movie and episode."""
        out = self._j("GET", "/Items", params={
            "userId": self.admin_user_id(), "Recursive": "true",
            "IncludeItemTypes": "Movie,Episode", "Fields": "Path",
        })
        return {it["Path"]: it["Id"] for it in out.get("Items", []) if it.get("Path")}

    def refresh_streams(self, item_id: str) -> None:
        """Re-read one item's files (its subtitle sidecars) without touching metadata,
        images, resume position or a playback in progress. Needed after a sidecar is
        added, renamed or replaced: left to the file watcher, the external track can
        drop out of the item."""
        self._j("POST", f"/Items/{item_id}/Refresh",
                params={"MetadataRefreshMode": "Default", "ImageRefreshMode": "None"})

    def refresh(self, item_id: str | None = None) -> None:
        if item_id:
            self._j("POST", f"/Items/{item_id}/Refresh",
                    params={"Recursive": "true", "MetadataRefreshMode": "FullRefresh",
                            "ImageRefreshMode": "FullRefresh",
                            "ReplaceAllMetadata": "false"})
        else:
            self._j("POST", "/Library/Refresh")

    def scanning(self) -> bool:
        """Whether a full library scan is running."""
        return any(t["Key"] == "RefreshLibrary" and t["State"] != "Idle"
                   for t in self._j("GET", "/ScheduledTasks"))

    def rebuild_card(self, kind: str) -> None:
        """Redraw the home-screen card of the "movie" or "show" libraries. Jellyfin draws
        it once from some title's artwork and keeps it; only a missing one is drawn again.
        Not ReplaceAllImages: on a library that re-downloads every title's artwork too.
        A card that isn't Jellyfin's own (960x540 poster.png) was picked by hand: kept."""
        ctype = {"movie": "movies", "show": "tvshows"}[kind]
        views = self._j("GET", "/UserViews", params={"userId": self.admin_user_id()})
        for v in views["Items"]:
            if v.get("CollectionType") != ctype:
                continue
            card = next((i for i in self._j("GET", f"/Items/{v['Id']}/Images")
                         if i["ImageType"] == "Primary"), None)
            if card:
                if not ((card.get("Width"), card.get("Height")) == (960, 540)
                        and (card.get("Path") or "").endswith("/poster.png")):
                    continue
                self._j("DELETE", f"/Items/{v['Id']}/Images/Primary")
            self._j("POST", f"/Items/{v['Id']}/Refresh",
                    params={"metadataRefreshMode": "Default", "imageRefreshMode": "Default"})


SCAN_WAIT_SECS = 60    # per scan; a full one takes ~30 s
SCAN_POLL_SECS = 2


def scan_until(jf: Any, done: Callable[[], bool],
               sleep: Callable[[float], None] = time.sleep) -> bool:
    """Scan the library and wait until `done()`; scan once more if it isn't by the end of
    the first. Never fire a scan and claim the result: one can miss a change on disk."""
    for _ in range(2):
        jf.refresh()
        sleep(SCAN_POLL_SECS)   # let it start before asking whether it's over
        for _ in range(SCAN_WAIT_SECS // SCAN_POLL_SECS):
            if not jf.scanning():
                break
            sleep(SCAN_POLL_SECS)
        if done():
            return True
    return False


if __name__ == "__main__":
    j = Jellyfin()
    info = j.info()
    print("jellyfin", info.get("Version"), "on", info.get("ServerName"))
    its = j.items()
    print(f"{len(its)} top-level items")
    for it in its[:12]:
        print(f"  {it['Type']:7} {it.get('ProductionYear','????')}  {it['Name']}")
