"""The one way titles enter the library. However a file got here, it ends the same way:
styled subtitles, one Jellyfin scan, and a check that Jellyfin lists it.

* Radarr/Sonarr grab (`grab`):          the arr imports it; its history says which files
* magnet / .torrent / free-text result: `organize.import_download` files it
* a file already on disk (`import_file`): the same, once he confirmed what it is
* anything else the arrs imported:      `heal`, which finds files that have no styled subs

The first three are jobs (`jobs.py`), worked by `tick` in the bot's poller. A job is
"downloading" until its library files are known, then those are saved in the job, so a
restart resumes at the subtitle step instead of importing again. When the server a title
belongs on is off (storage.py), its job says so once and waits for it.

A download is recognised by its infohash, never by its title: "Louis Theroux: Miami Mega
Jail" is not in "Louis.Theroux.Miami.Mega.Jail.S01E01...", and a job matched that way was
reported as imported 30 minutes before it was (2026-12-24).
"""
from __future__ import annotations

import json
import re
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from homelab_core.state import JsonFile

from . import jobs, organize, storage, subs
from .clients.arr import Radarr, Sonarr
from .clients.jellyfin import Jellyfin, scan_until
from .clients.qbit import Qbit
from .config import CFG

Notify = Callable[[int, str], None]     # (channel id, 0 = the owner's DM; text)

NEVER_STARTED_SECS = 2 * 3600    # no such torrent / no grab in the arr's history
NOT_IMPORTED_SECS = 30 * 60      # downloaded, not in the arr's queue, not imported either
CLOCK_SLACK_SECS = 120
RECENT_SECS = 6 * 3600           # what `heal` looks at
_BTIH = re.compile(r"xt=urn:btih:([0-9a-fA-F]{40})\b")
_ACTIONS = CFG.log_dir / "actions.jsonl"
_seen = JsonFile(CFG.state_dir / "reconciled.json", list)   # files `heal` is done with


# ───────────────────────────  subtitles + Jellyfin  ───────────────────────────

def current_path(path: str) -> str:
    """Where this video is now: media-transcoder may have turned the .mkv into an .mp4."""
    p = Path(path)
    if p.exists() or not p.parent.is_dir():
        return path
    return next((str(f) for f in sorted(p.parent.iterdir())
                 if f.stem == p.stem and f.suffix.lower() in organize.VIDEO_EXT), path)


@dataclass(frozen=True)
class Subbed:
    """What the subtitle step did to one video."""
    text: str
    changed: bool = False   # its files changed: Jellyfin must read them again
    news: bool = True       # False: it already had our styled track


def _attach(video: str, lang: str, mode: str, channel_id: int) -> Subbed:
    """Give one video its styled subtitles."""
    p = Path(video)
    if not p.is_file():
        return Subbed(f"no such file: {video}")
    src = subs.pick_source(video, lang)
    if src is None:
        info = subs.probe(video)
        return Subbed(f"no {lang} subtitle found for {p.name} — not embedded, no release "
                f"sidecar, nothing online. embedded tracks: "
                f"{[e['lang'] for e in info['embedded']] or 'none'}.")
    kind, ref = src
    if kind == "done":
        if not subs.needs_restyle(video, lang):
            done = subs.ensure_compat(video, lang)
            if done:
                return Subbed(f"{p.name}: styled {lang} track updated ({'; '.join(done)}).",
                              changed=True, news=False)
            return Subbed(f"{p.name} already has the current styled {lang} track.", news=False)
        # style is stale (e.g. font changed): restyle from our existing styled track
        side = subs.our_ass(video, lang)
        kind, ref = ("sidecar", str(side)) if side else ("embedded", "0")
    note = {"embedded": "embedded track (release-synced)",
            "sidecar": "release sidecar (synced)",
            "online": "fetched online — check timing"}[kind]
    try:
        ass = (subs.to_styled_ass(video, embedded_rel_index=ref) if kind == "embedded"
               else subs.to_styled_ass(ref))
    except Exception as e:  # noqa: BLE001
        return Subbed(f"subtitle conversion failed: {e}")

    if mode == "soft":
        final = subs.write_sidecar(video, ass, lang)
        if kind == "online":
            subs.cleanup_online(ref)
        _log(video=video, sidecar=final, lang=lang, mode="soft", source=kind)
        return Subbed(f"Added styled {lang} subs: {subs.compat_sidecar(video, lang).name} "
                f"(default, plays everywhere) + {Path(final).name} (full style); "
                f"video untouched. source: {note}.", changed=True)

    j = jobs.create("burn", p.name, channel_id, video=video, lang=lang, report=True)
    subs.burn_async(video, ass, j.id)
    _log(video=video, lang=lang, mode="burn", job=j.id, source=kind)
    return Subbed(f"Burning styled {lang} subs into {p.name} (job {j.id}). source: {note}. "
            f"Slow on this box — I'll report when done.")


def _log(**kw: Any) -> None:
    with _ACTIONS.open("a") as f:
        f.write(json.dumps({"ts": time.time(), "tool": "attach_subs", **kw}) + "\n")


def _publish(files: list[str], changed: set[str], jf: Any,
             sleep: Callable[[float], None]) -> str:
    """Have Jellyfin pick up these videos: one scan if it doesn't list them all, and a
    re-read of the ones it does whose sidecars changed. Returns a problem, or ""."""
    known = jf.ids_by_path()
    for f in changed & known.keys():
        jf.refresh_streams(known[f])

    def missing() -> list[str]:
        ids = jf.ids_by_path()
        return [Path(f).name for f in files if current_path(f) not in ids]

    if all(f in known for f in files) or scan_until(jf, lambda: not missing(), sleep):
        return ""
    return f"⚠️ Jellyfin doesn't list {', '.join(missing())} after two scans."


def deliver(files: list[str], lang: str = "en", mode: str = "soft", channel_id: int = 0,
            jf: Any = None, sleep: Callable[[float], None] = time.sleep
            ) -> tuple[list[Subbed], str]:
    """Finish videos that are in the library: subtitles for each, then Jellyfin once for
    all. Returns the outcome per file, and a problem with Jellyfin ("" if it lists them all)."""
    files = [current_path(f) for f in files]
    done = []
    for f in files:
        try:
            done.append(_attach(f, lang, mode, channel_id))
        except Exception as e:  # noqa: BLE001 — one file must not stop the rest
            done.append(Subbed(f"subtitle step failed for {Path(f).name}: {e}"))
    try:
        changed = {f for f, d in zip(files, done, strict=True) if d.changed}
        return done, _publish(files, changed, jf or Jellyfin(), sleep)
    except Exception as e:  # noqa: BLE001 — the files are in place either way
        return done, f"⚠️ couldn't update Jellyfin: {e}"


# ───────────────────────────  jobs  ───────────────────────────

def tick(notify: Notify, torrents: list[dict] | None = None) -> None:
    """Move every open job along. A service that is down just means "try again next time"."""
    work = [j for j in jobs.open_jobs() if j.kind != "burn"]
    if torrents is None and any("files" not in j.detail and j.kind != "import" for j in work):
        try:
            torrents = Qbit().torrents()
        except Exception as e:  # noqa: BLE001
            print(f"intake: qBittorrent: {e}", flush=True)
    for j in work:
        try:
            _step(j, torrents, notify)
        except Exception:  # noqa: BLE001
            traceback.print_exc()
    for j in jobs.all_jobs():
        if j.kind == "burn" and j.state != "open" and j.detail.get("report"):
            jobs.update(j.id, report=False)
            notify(j.channel_id, f"{'✅' if j.state == 'done' else '⚠️'} {j.title}: {j.last_report}")


def _step(j: jobs.Job, torrents: list[dict] | None, notify: Notify) -> None:
    try:
        _work(j, torrents, notify)
    except _Waiting as e:
        if j.detail.get("waiting_for") != e.server:
            jobs.update(j.id, waiting_for=e.server, last_report=str(e))
            notify(j.channel_id, f"⏸️ {j.title}: {e}. I'll go on when it's back.")


def _work(j: jobs.Job, torrents: list[dict] | None, notify: Notify) -> None:
    waiting = j.detail.get("waiting_for")
    if waiting:
        if storage.free_bytes(storage.by_name(waiting)) is None:
            return
        jobs.update(j.id, waiting_for=None)
        j.detail["waiting_for"] = None
    files, head = j.detail.get("files"), j.detail.get("head", "")
    if files is None:
        try:
            if j.kind == "import":
                found = _file(j, j.detail["path"])
            elif torrents is None:
                return
            else:
                found = (_from_magnet if j.kind == "magnet" else _from_arr)(j, torrents)
        except _Failed as e:
            jobs.update(j.id, state="error", last_report=str(e))
            notify(j.channel_id, f"⚠️ {j.title}: {e}")
            return
        if found is None:
            return
        files, head = found
        jobs.update(j.id, files=files, head=head, last_report="imported, adding subtitles")
    off = storage.offline(files)
    if off:
        raise _Waiting(off.name, f"imported, but {off.name} went offline before I could add subs")
    done, problem = deliver(files, j.detail.get("subs_lang", "en"),
                             j.detail.get("subs_mode", "soft"), j.channel_id)
    _mark_seen(files)   # his choice of subtitles stands: `heal` would add English ones
    jobs.update(j.id, state="done", last_report=problem or f"imported {len(files)} file(s)")
    lines = [d.text for d in done]
    if len(files) > 1:
        lines = [f"  • {Path(f).name}: {ln}" for f, ln in zip(files, lines, strict=True)]
    notify(j.channel_id, "\n".join([head, *lines, problem or "In Jellyfin."]))


class _Failed(Exception):
    """The job can't go on; the message is for the owner."""


class _Waiting(Exception):
    """The job goes on when this server is back."""

    def __init__(self, server: str, message: str):
        super().__init__(message)
        self.server = server


def _downloading(j: jobs.Job, t: dict) -> bool:
    pct = (t.get("progress") or 0) * 100
    if pct >= 100:
        return False
    # the DMs about progress come from qbmonitor; this is for `job_status`
    if abs(pct - j.detail.get("last_pct", -9)) >= 10:
        jobs.update(j.id, last_pct=pct, last_report=f"downloading {pct:.0f}%")
    return True


def _from_arr(j: jobs.Job, torrents: list[dict]) -> tuple[list[str], str] | None:
    """The files Radarr/Sonarr imported for a grab, once it is through with it."""
    arr = Radarr() if j.detail.get("media_kind") == "movie" else Sonarr()
    since = j.created - CLOCK_SLACK_SECS
    ih = j.detail.get("infohash")
    if not ih:
        guid = j.detail.get("guid") or ""
        m = _BTIH.search(guid)
        ih = arr.download_id(guid, since) or (m.group(1).lower() if m else None)
        if not ih:
            if time.time() - j.created > NEVER_STARTED_SECS:
                raise _Failed(f"{type(arr).__name__} never started this download.")
            return None
        jobs.update(j.id, infohash=ih)
    t = next((t for t in torrents if t.get("hash", "").lower() == ih), None)
    if (t and _downloading(j, t)) or any((q.get("downloadId") or "").lower() == ih
                                         for q in arr.queue()):
        # downloading, importing, or stuck (housekeeping.StuckImports reports that)
        if j.detail.get("gone_since"):
            jobs.update(j.id, gone_since=None)
        return None
    history = arr.history(ih, since)
    files = [h["data"]["importedPath"] for h in reversed(history)
             if h["eventType"] == "downloadFolderImported" and h["data"].get("importedPath")]
    if files:
        return list(dict.fromkeys(files)), f"✅ **{j.title}** imported."
    failed = next((h for h in history if h["eventType"] == "downloadFailed"), None)
    if failed:
        raise _Failed(f"download failed: {failed['data'].get('message') or 'no reason given'}")
    gone = j.detail.get("gone_since")
    if gone is None:
        jobs.update(j.id, gone_since=time.time())
    elif time.time() - gone > NOT_IMPORTED_SECS:
        raise _Failed(f"{type(arr).__name__} dropped the download without importing it.")
    return None


def _from_magnet(j: jobs.Job, torrents: list[dict]) -> tuple[list[str], str] | None:
    """File a finished torrent of ours into the library and drop it from qBittorrent."""
    tag, ih = j.detail.get("tag"), (j.detail.get("infohash") or "").lower()
    t = next((t for t in torrents
              if (tag and tag in [x.strip() for x in (t.get("tags") or "").split(",")])
              or (ih and t.get("hash", "").lower() == ih)), None)
    if t is None:
        if time.time() - j.created > NEVER_STARTED_SECS:
            raise _Failed("never showed up in qBittorrent.")
        return None
    if not ih:   # added from a .torrent URL
        jobs.update(j.id, infohash=t["hash"].lower())
    if _downloading(j, t):
        return None
    content = t.get("content_path") or t.get("save_path") or ""
    found = _file(j, content)
    try:
        Qbit().delete([t["hash"]], delete_files=False)   # files already moved out
    except Exception as e:  # noqa: BLE001
        print(f"intake: couldn't drop torrent {j.title}: {e}", flush=True)
    return found


def _file(j: jobs.Job, content: str) -> tuple[list[str], str]:
    """Move a download, or a file he pointed at, into the library."""
    known = j.detail.get("ident")
    try:
        res = organize.import_download(content, title_hint=j.detail.get("title_hint"),
                                       kind_hint=j.detail.get("media_kind", "auto"),
                                       ident=organize.Identity(**known) if known else None,
                                       server=j.detail.get("server") or None)
    except storage.Offline as e:
        raise _Waiting(e.server, f"not filed yet: {e}") from e
    except Exception as e:
        off = next((x for x in storage.locations() if storage.free_bytes(x) is None), None)
        if off and isinstance(e, OSError) and not isinstance(e, FileExistsError):
            raise _Waiting(off.name, f"{off.name} went offline while I was filing it") from e
        raise _Failed(f"import failed: {e} (files left at {content})") from e
    head = [f"✅ **{j.title}** imported → {res['library_path']} ({res['count']} file(s))"]
    if res["skipped"]:
        head.append("  skipped (couldn't place): " + ", ".join(res["skipped"]))
    note = organize.leftovers_note(res, content)
    return res["imported"], "\n".join(head + ([note] if note else []))


# ───────────────────────────  what the arrs imported on their own  ───────────────────────────

def _mark_seen(files: list[str]) -> None:
    with _seen.edit() as seen:
        seen += [f for f in files if f not in seen]
        del seen[:-500]


def _recent_files() -> list[tuple[str, str]]:
    """(title, path) of every file Radarr/Sonarr imported lately."""
    found: list[tuple[str, dict]] = []
    try:
        found += [(m["title"], m["movieFile"]) for m in Radarr().list() if m.get("movieFile")]
    except Exception as e:  # noqa: BLE001
        print(f"heal: Radarr: {e}", flush=True)
    try:
        s = Sonarr()
        for show in s.list():
            if show.get("statistics", {}).get("episodeFileCount"):
                found += [(show["title"], f) for f in s.episode_files(show["id"])]
    except Exception as e:  # noqa: BLE001
        print(f"heal: Sonarr: {e}", flush=True)
    out = []
    for title, f in found:
        try:
            added = datetime.fromisoformat(f["dateAdded"].replace("Z", "+00:00")).timestamp()
        except (KeyError, ValueError):
            added = time.time()
        if f.get("path") and time.time() - added <= RECENT_SECS:
            out.append((title, f["path"]))
    return out


def _claimed() -> set[str]:
    """Files an open job will deliver (a season pack is imported one episode at a time)."""
    out: set[str] = set()
    for j in jobs.open_jobs():
        out |= set(j.detail.get("files") or [])
        if j.kind == "download" and j.detail.get("infohash"):
            arr = Radarr() if j.detail.get("media_kind") == "movie" else Sonarr()
            out |= {h["data"].get("importedPath") or "" for h in
                    arr.history(j.detail["infohash"], j.created - CLOCK_SLACK_SECS)}
    return out


def heal(notify: Notify) -> None:
    """Self-heal: a recent import without the current styled English track gets one,
    however it was downloaded (Jellyseerr, the arrs' own UI)."""
    seen = set(_seen.load())
    todo = [(t, p) for t, p in _recent_files() if p not in seen]
    if todo:
        claimed = _claimed()
        todo = [(t, p) for t, p in todo if p not in claimed]
    off = storage.offline([p for _, p in todo])
    if off:     # its files can wait
        todo = [(t, p) for t, p in todo if storage.location_of(p) != off]
    if not todo:
        return
    videos = [(t, p) for t, p in todo if Path(p).suffix.lower() in (".mkv", ".mp4", ".m4v")]
    done, problem = deliver([p for _, p in videos])
    _mark_seen([p for _, p in todo])
    msgs = [f"🎬 **{t}** — {d.text}" for (t, _), d in zip(videos, done, strict=True) if d.news]
    if msgs or problem:
        notify(0, "\n".join(msgs + ([problem] if problem else [])))

