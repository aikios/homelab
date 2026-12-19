"""Import watchdog + 6-hourly housekeeping.

Why (2026-12-11): In the Mood for Love finished downloading but Radarr held it at
"importPending: Not enough free space" for hours, and nobody was told. The import
would have cost ~0 bytes (downloads and library share one disk and the arrs
hardlink), but the arrs' free-space check counts the full file size anyway.

* `ensure_import_settings` — when an arr hardlinks and its root folder is on the same
  filesystem as the downloads dir, its free-space check is meaningless: turn it off.
  Runs at bot start and on every housekeeping pass, so a reset arr is re-fixed.
* `StuckImports` — driven by the bot poller: DMs the owner once about any arr
  download that has sat completed-but-not-imported for GRACE_SECS, with the arr's
  own reason and the free space.
* `main` (media-concierge-trash.timer, every 6 h) — re-applies the settings, deletes
  watched movies past their grace period (`watched_cleanup`), empties the trash, nudges the arrs to retry pending imports, and DMs when free space is
  below the floor, listing download leftovers no torrent owns (never deletes them:
  some are manual imports still waiting).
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

from . import disk
from .clients.arr import Radarr, Sonarr
from .clients.qbit import Qbit
from .config import CFG

CHECK_SECS = int(os.getenv("MEDIA_CONCIERGE_STUCK_CHECK_MIN", "5")) * 60
GRACE_SECS = int(os.getenv("MEDIA_CONCIERGE_STUCK_GRACE_MIN", "10")) * 60
ORPHAN_MIN_AGE_SECS = 24 * 3600
_STATE = CFG.state_dir / "stuck_imports.json"
# trackedDownloadState values that mean "downloaded, but the arr hasn't imported it"
_STUCK_STATES = {"importPending", "importBlocked", "importFailed", "failedPending"}


def _arrs() -> list[Any]:
    return [Radarr(), Sonarr()]


def _same_fs(a: str, b: str) -> bool:
    try:
        return os.stat(a).st_dev == os.stat(b).st_dev
    except OSError:
        return False


def ensure_import_settings(arrs: list[Any] | None = None,
                           downloads: str | None = None) -> list[str]:
    """Skip the arr free-space check where imports are hardlinks on one filesystem.
    Returns a line per arr changed."""
    downloads = downloads or CFG.media_downloads
    changed = []
    for arr in arrs if arrs is not None else _arrs():
        mm = arr._j("GET", "/config/mediamanagement")
        if (mm.get("copyUsingHardlinks") and not mm.get("skipFreeSpaceCheckWhenImporting")
                and _same_fs(downloads, arr.root_folder())):
            mm["skipFreeSpaceCheckWhenImporting"] = True
            arr._j("PUT", "/config/mediamanagement", json=mm)
            changed.append(f"{type(arr).__name__}: free-space import check off "
                           f"(hardlinks on one filesystem)")
    return changed


def _reason(item: dict) -> str:
    msgs = [m for s in item.get("statusMessages") or [] for m in s.get("messages") or []]
    msgs += [item["errorMessage"]] if item.get("errorMessage") else []
    return "; ".join(dict.fromkeys(msgs)) or item.get("trackedDownloadState", "?")


def stuck_items(arrs: list[Any] | None = None) -> list[dict]:
    """Completed downloads an arr has not imported: [{key, arr, title, reason}]."""
    out = []
    for arr in arrs if arrs is not None else _arrs():
        for it in arr.queue():
            if (it.get("trackedDownloadState") in _STUCK_STATES
                    or (it.get("status") == "completed"
                        and it.get("trackedDownloadStatus") in ("warning", "error"))):
                name = type(arr).__name__
                out.append({"key": f"{name}:{it.get('downloadId') or it.get('id')}",
                            "arr": name, "title": it.get("title", "?"),
                            "reason": _reason(it)})
    return out


class StuckImports:
    """Owner DM, once per stuck download (and again only if its reason changes)."""

    def __init__(self, path: Path = _STATE):
        self.path = path
        self.last = 0.0

    def _load(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}

    def tick(self, notify: Callable[[str], None], items: list[dict] | None = None,
             now: float | None = None) -> None:
        now = now or time.time()
        if items is None:
            if now - self.last < CHECK_SECS:
                return
            self.last = now
            items = stuck_items()
        seen = self._load()
        cur = {}
        for it in items:
            rec = seen.get(it["key"])
            if rec is None or rec.get("reason") != it["reason"]:
                rec = {"first": now, "reason": it["reason"], "told": False}
            if not rec["told"] and now - rec["first"] >= GRACE_SECS:
                mins = int((now - rec["first"]) // 60)
                try:
                    notify(f"⚠️ {it['arr']} hasn't imported **{it['title']}** "
                           f"({mins}m): {it['reason']} · {disk.free_gb():.1f} GB free")
                    rec["told"] = True
                except Exception as e:  # noqa: BLE001
                    print(f"stuck-import DM failed, will retry: {e}")
            cur[it["key"]] = rec
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(cur, indent=1))
        tmp.replace(self.path)


def orphan_downloads(torrents: list[dict], downloads: str | None = None,
                     now: float | None = None) -> list[tuple[str, int]]:
    """Top-level entries of the downloads dir that no torrent's content lives in and
    that haven't changed for a day: [(path, bytes)], largest first."""
    root = Path(downloads or CFG.media_downloads)
    now = now or time.time()
    owned = {str(Path(t.get("content_path") or "")).rstrip("/") for t in torrents}
    out = []
    for p in root.iterdir() if root.is_dir() else []:
        if p.name.startswith(".") or str(p) in owned or any(o.startswith(f"{p}/") for o in owned):
            continue
        try:
            if now - p.stat().st_mtime < ORPHAN_MIN_AGE_SECS:
                continue
        except OSError:
            continue
        size = disk._du(str(p))
        if size:
            out.append((str(p), size))
    return sorted(out, key=lambda x: -x[1])


def _watched_cleanup() -> list[str]:
    """Watched movies past their grace period (before the trash is emptied)."""
    from .clients.arr import Radarr as _Radarr
    from .clients.jellyfin import Jellyfin
    from .watched_cleanup import WatchedCleanup
    return WatchedCleanup().run(Jellyfin(), _Radarr())


def _subs_compat() -> list[str]:
    """Every styled video gets the current subtitle layout (styled .ass, default SRT);
    covers files the transcoder re-delivered and anything made before the layout."""
    from . import subs
    from .clients.jellyfin import Jellyfin
    changed: dict[str, list[str]] = {}
    lines = []
    for video in subs.library_videos([CFG.media_movies, CFG.media_shows]):
        try:
            done = subs.ensure_compat(video)
        except Exception as e:  # noqa: BLE001 — one bad file never stops the pass
            lines.append(f"subs compat failed for {Path(video).name}: {e}")
            continue
        if done:
            changed[video] = done
    if changed:
        jf = Jellyfin()
        ids = jf.ids_by_path()
        for video, done in changed.items():
            if video in ids:
                jf.refresh_streams(ids[video])
            lines.append(f"subs {Path(video).name}: {'; '.join(done)}")
    lines.append(f"subs compat: {len(changed)} video(s) updated")
    return lines


def _empty_trash() -> str:
    p = subprocess.run([str(Path(sys.executable).with_name("trash-empty")), "-f"],
                       check=False, capture_output=True, text=True, timeout=600)
    return f"trash-empty exit {p.returncode}"


def _dm(text: str) -> None:
    from homelab_core.notify import send_discord_dm
    send_discord_dm(text, token=CFG.discord_bot_token or None,
                    owner_id=str(CFG.owner_discord_id or "") or None)


def main() -> None:
    before = disk.free_gb()
    lines = []
    for step in (ensure_import_settings, _subs_compat, _watched_cleanup, _empty_trash):
        try:
            r = step()
            lines += r if isinstance(r, list) else [r]
        except Exception as e:  # noqa: BLE001
            lines.append(f"{step.__name__} failed: {e}")
    for arr in _arrs():   # retry anything that was waiting on space
        try:
            arr._j("POST", "/command", json={"name": "RefreshMonitoredDownloads"})
        except Exception as e:  # noqa: BLE001
            lines.append(f"{type(arr).__name__} refresh failed: {e}")
    free = disk.free_gb()
    lines.append(f"free {before:.1f} -> {free:.1f} GB (floor {CFG.min_free_gb})")
    print("\n".join(lines))
    if free < CFG.min_free_gb:
        try:
            orphans = orphan_downloads(Qbit().torrents())
        except Exception:  # noqa: BLE001
            orphans = []
        msg = [(f"💾 Low disk: {free:.1f} GB free (floor {CFG.min_free_gb} GB). "
                "Imports and the transcoder may stall.")]
        if orphans:
            msg.append("Download leftovers no torrent owns:")
            msg += [f"  {s / disk.GB:5.1f} GB  {Path(p).name[:60]}" for p, s in orphans[:8]]
        msg.append("Ask me to reclaim space or delete any of these.")
        _dm("\n".join(msg))


if __name__ == "__main__":
    main()
