"""Identify a loose file and file it into the Jellyfin library layout.

Layout Jellyfin/arr expect:
  Movies:  <MEDIA_CONCIERGE_MOVIES_DIR>/<Title> (<Year>)/<Title> (<Year>).<ext>
  Shows:   <MEDIA_SHOWS>/<Title>/Season <NN>/<Title> - S<NN>E<NN>.<ext>
Metadata (cast, plot, art) is scraped by Jellyfin from the folder name + year on scan,
so getting the name/year right is the whole job.
"""
from __future__ import annotations

import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from guessit import guessit

from . import join
from .clients.arr import Radarr, Sonarr
from .config import CFG

JUNK_NAMES = {".DS_Store"}
JUNK_GLOBS = ["._*", "*.nfo.bak", "*sample*", "*.txt", "*.exe", "*.lnk", "RARBG*", "*.jpg"]
VIDEO_EXT = {".mkv", ".mp4", ".avi", ".m4v", ".mov", ".ts", ".webm"}
SUB_EXT = {".srt", ".ass", ".ssa", ".sub", ".vtt"}


@dataclass
class Identity:
    kind: str                      # movie | episode
    title: str
    year: int | None = None
    season: int | None = None
    episode: int | None = None
    tmdb_id: int | None = None
    tvdb_id: int | None = None
    runtime: int | None = None     # minutes, from the matched film
    resolution: str | None = None
    source: str | None = None
    confidence: str = "guess"      # guess | matched
    candidates: list[dict] = field(default_factory=list)


def _biggest_video(path: Path) -> Path | None:
    if path.is_file():
        return path if path.suffix.lower() in VIDEO_EXT else None
    vids = [p for p in path.rglob("*") if p.suffix.lower() in VIDEO_EXT and p.is_file()]
    return max(vids, key=lambda p: p.stat().st_size) if vids else None


_PART_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
               "i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5}
_PART_RE = re.compile(r"\b(?:part|pt)\.?\s*(\d+|one|two|three|four|five|iii|ii|iv|i|v)\b", re.IGNORECASE)


def _part_of(name: str) -> int | None:
    """The part number a title names ("Recap Part 2", "Dune: Part Two"), if any."""
    m = _PART_RE.search(name or "")
    if not m:
        return None
    n = m.group(1).lower()
    return int(n) if n.isdigit() else _PART_WORDS[n]


def _norm(title: str) -> str:
    """Title for comparison: case, punctuation and "&" folded."""
    t = (title or "").casefold().replace("&", " and ").replace("'", "").replace("\u2019", "")
    return " ".join(re.sub(r"[\W_]+", " ", t).split())


def _no_article(norm: str) -> str:
    return re.sub(r"^(?:the|a|an) (?=.)", "", norm)


def _pick_movie_hit(hits: list[dict], name: str, title: str,
                    year: int | None) -> tuple[dict | None, list[dict]]:
    """Choose the lookup hit for a movie: (hit, []), or (None, the films it could be).

    Never "the first hit": Radarr orders by popularity, so a bare "Ritual" returned
    The Ritual (2025) for Anno's Ritual (2000). A hit is taken only when its title
    matches and nothing else in the results fits as well."""
    want = _part_of(name)
    if want is not None:
        # guessit drops "Part N" from the title it parses, so match the part itself
        for h in hits:
            if _part_of(h["title"]) == want:
                return h, []
        hits = [h for h in hits if _part_of(h["title"]) is None]
        if not hits:
            return None, []
    else:
        top_part = _part_of(hits[0]["title"])
        if top_part is not None and any(_part_of(h["title"]) not in (None, top_part) for h in hits):
            return None, hits

    # the whole name is a title ("2001 A Space Odyssey"): its number isn't a year
    whole = [h for h in hits if _norm(h["title"]) == _norm(name)]
    if whole and year is not None and str(year) in _norm(name).split():
        return (whole[0], []) if len(whole) == 1 else (None, whole)

    key = _norm(title)
    exact = [h for h in hits if _norm(h["title"]) == key]
    loose = [h for h in hits if _no_article(_norm(h["title"])) == _no_article(key)]
    alt = [h for h in hits if key in {_norm(h.get("originalTitle") or ""),
                                     *(_norm(a.get("title") or "") for a in h.get("alternateTitles") or [])}]
    if year is None:
        fits = loose or alt or hits
        return (fits[0], []) if len(fits) == 1 else (None, fits)
    # release years are often one off (festival vs. general release)
    for slack in (0, 1):
        for tier in (exact, loose, alt):
            near = [h for h in tier if abs((h.get("year") or 0) - year) <= slack]
            if near:
                return (near[0], []) if len(near) == 1 else (None, near)
    if len(hits) == 1 and abs((hits[0].get("year") or 0) - year) <= 1:
        return hits[0], []
    return None, loose or alt or hits


def _candidate(h: dict) -> dict:
    c = {"title": h["title"], "year": h.get("year"), "tmdbId": h.get("tmdbId")}
    if h.get("originalTitle") and h["originalTitle"] != h["title"]:
        c["originalTitle"] = h["originalTitle"]
    return c


MAX_LISTED = 10  # films named in the question


def ambiguous_message(ident: Identity) -> str:
    """The question to put to the owner, with what to pass back once he answers."""
    names = "; ".join(
        f"{c['title']} ({c.get('year') or 'no year'})"
        + (f" / {c['originalTitle']}" if c.get("originalTitle") else "")
        + (f" [tmdb:{c['tmdbId']}]" if c.get("tmdbId") else "")
        for c in ident.candidates[:MAX_LISTED])
    if len(ident.candidates) > MAX_LISTED:
        names += f"; and {len(ident.candidates) - MAX_LISTED} more"
    return (f"ambiguous title, could be: {names or 'nothing that matches'}. "
            'Say which with title_hint, e.g. "Title (Year) tmdb:ID".')


def _existing_videos(folder: Path) -> list[Path]:
    if not folder.is_dir():
        return []
    return [p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in VIDEO_EXT]


def _check_movie_slot(ident: Identity, folder: Path) -> None:
    """Refuse an uncertain match, and refuse to replace a movie already in the library
    (any extension: the transcoder turns .mkv into .mp4). Raised before anything moves,
    so the download stays put and the caller reports it."""
    if ident.confidence == "ambiguous":
        raise ValueError(ambiguous_message(ident))
    if ident.year is None:  # lookup failed or found nothing: don't file as "Title (None)"
        raise ValueError(f"couldn't identify {ident.title!r}. "
                         'Say which with title_hint, e.g. "Title (Year) tmdb:ID".')
    existing = _existing_videos(folder)
    if existing:
        raise FileExistsError(f"already in the library, not overwriting: {existing[0]}")


_TMDB_RE = re.compile(r"\btmdb(?:id)?[:=\-](\d+)\b", re.IGNORECASE)


def identify(path: str, title_hint: str | None = None, kind_hint: str = "auto") -> Identity:
    """Work out what a file / release name is. `title_hint` may carry a `tmdb:ID`, which
    settles a movie outright; `kind_hint` ("movie") keeps guessit from reading a title
    like "Blade Runner 2049" as an episode."""
    p = Path(path)
    vid = _biggest_video(p)
    tmdb = _TMDB_RE.search(title_hint or "")
    if tmdb:
        title_hint = _TMDB_RE.sub("", title_hint or "").strip(" []()-")
        # the strip above can take the ")" of "Title (Year)" with it; guessit doesn't mind
    name_for_guess = title_hint or (vid.name if vid else p.name)
    opts = {"type": "movie"} if tmdb or kind_hint == "movie" else {}
    g = guessit(name_for_guess, opts)
    kind = "episode" if g.get("type") == "episode" or g.get("episode") else "movie"
    if opts:
        kind = "movie"
    year = g.get("year")
    if kind == "movie" and year is None:
        # a hint without a year ("Ritual"): the release name usually has it
        for other in (vid.name if vid else "", p.name):
            year = guessit(other, {"type": "movie"}).get("year") if other else None
            if year is not None:
                break
    ident = Identity(
        kind=kind,
        title=str(g.get("title") or title_hint or p.stem),
        year=year,
        season=g.get("season"),
        episode=g.get("episode") if isinstance(g.get("episode"), int) else None,
        resolution=g.get("screen_size"),
        source=g.get("source"),
    )
    # confirm against the arr metadata proxies
    try:
        if kind == "movie":
            if tmdb:
                hits = Radarr().lookup(f"tmdb:{tmdb.group(1)}")
                best, fits = (hits[0], []) if hits else (None, [])
            else:
                term = f"{ident.title} {ident.year}" if ident.year else ident.title
                hits = Radarr().lookup(term)
                best, fits = (_pick_movie_hit(hits, name_for_guess, ident.title, ident.year)
                              if hits else (None, []))
                if best is None and title_hint and title_hint != term:
                    # "2001 A Space Odyssey" is parsed as year 2001: look it up as written
                    again = Radarr().lookup(title_hint)
                    if again:
                        best, more = _pick_movie_hit(again, title_hint, ident.title, ident.year)
                        hits, fits = hits or again, fits or more
            ident.candidates = [_candidate(h) for h in fits or hits]
            if best is not None:
                ident.title, ident.year = best["title"], best.get("year")
                ident.tmdb_id = best.get("tmdbId")
                ident.runtime = best.get("runtime")
                ident.confidence = "matched"
            elif hits or tmdb:
                ident.confidence = "ambiguous"
        else:
            hits = Sonarr().lookup(ident.title)[:5]
            ident.candidates = [{"title": h["title"], "year": h.get("year"),
                                 "tvdbId": h.get("tvdbId")} for h in hits]
            if hits:
                best = hits[0]
                ident.title = best["title"]
                ident.tvdb_id = best.get("tvdbId")
                ident.confidence = "matched"
    except Exception:  # noqa: BLE001 -- identification is best-effort
        pass
    return ident


def _safe(name: str) -> str:
    return re.sub(r'[<>:"/\\|?*]', "", name).strip()


def clean_junk(root: str) -> list[str]:
    removed = []
    rp = Path(root)
    for f in rp.rglob("*"):
        if not f.exists():
            continue
        if f.name in JUNK_NAMES or any(f.match(g) for g in JUNK_GLOBS):
            try:
                f.unlink()
                removed.append(str(f))
            except OSError:
                pass
    # prune now-empty dirs
    for d in sorted((p for p in rp.rglob("*") if p.is_dir()), key=lambda p: -len(p.parts)):
        try:
            d.rmdir()
            removed.append(str(d) + "/")
        except OSError:
            pass
    return removed


def _file_movie(vids: list[Path], ident: Identity, op) -> tuple[Path, str, list[Path]]:
    """File a movie download as Title (Year): (folder, the library file, the
    source file or files). Several are parts: joined into one file, themselves left where
    they are; see join.py."""
    base = f"{_safe(ident.title)} ({ident.year})"
    folder = Path(CFG.media_movies) / base
    _check_movie_slot(ident, folder)
    files = join.movie_files(vids, ident.runtime)
    folder.mkdir(parents=True, exist_ok=True)
    if len(files) > 1:
        dest = folder / f"{base}.mkv"
        try:
            join.join(files, dest)
        except Exception:
            if not any(folder.iterdir()):
                folder.rmdir()
            raise
        return folder, str(dest), files
    dest = folder / f"{base}{files[0].suffix.lower()}"
    op(str(files[0]), str(dest))
    return folder, str(dest), files


def _left_behind(src: Path) -> list[str]:
    """Videos still in a download after its import, samples aside."""
    return [str(p.relative_to(src)) for p in _video_files(src)] if src.is_dir() else []


def import_file(path: str, ident: Identity, copy: bool = False) -> dict:
    """Move/copy the identified video (+ sibling subs) into the library. Returns result dict."""
    src = Path(path)
    vid = _biggest_video(src)
    if not vid:
        raise ValueError(f"no video file found under {path}")

    op = shutil.copy2 if copy else shutil.move
    joined: list[str] = []
    if ident.kind == "movie":
        folder, dest, files = _file_movie(_video_files(src) or [vid], ident, op)
        base, moved = folder.name, [dest]
        joined = [f.name for f in files] if len(files) > 1 else []
    else:
        se = f"S{ident.season or 1:02d}E{ident.episode or 1:02d}"
        folder = Path(CFG.media_shows) / _safe(ident.title) / f"Season {ident.season or 1:02d}"
        base = f"{_safe(ident.title)} - {se}"
        folder.mkdir(parents=True, exist_ok=True)
        dest_vid = folder / f"{base}{vid.suffix.lower()}"
        if dest_vid.exists():
            raise FileExistsError(f"already in the library, not overwriting: {dest_vid}")
        op(str(vid), str(dest_vid))
        moved = [str(dest_vid)]

    # carry sibling subtitle files, renamed to match + keep language suffix
    # (not for joined parts: each part's subtitle covers only that part)
    for sib in [] if joined else list(vid.parent.iterdir()):
        if sib.suffix.lower() in SUB_EXT and sib.is_file():
            lang = ""
            m = re.search(r"\.([a-z]{2,3})(\.forced)?" + re.escape(sib.suffix) + r"$", sib.name, re.I)
            if m:
                lang = "." + m.group(1).lower() + (m.group(2) or "")
            dest_sub = folder / f"{base}{lang or '.und'}{sib.suffix.lower()}"
            op(str(sib), str(dest_sub))
            moved.append(str(dest_sub))

    junk = clean_junk(str(src)) if src.is_dir() else []
    return {"library_path": str(folder), "files": moved, "cleaned": junk,
            "joined": joined, "left_behind": _left_behind(src), "identity": ident.__dict__}


# ───────────────  full-download import (single file OR season pack)  ───────────────

def _video_files(path: Path) -> list[Path]:
    """All real video files under a download (dir or file), samples excluded."""
    if path.is_file():
        return [path] if path.suffix.lower() in VIDEO_EXT else []
    return sorted(
        p for p in path.rglob("*")
        if p.is_file() and p.suffix.lower() in VIDEO_EXT
        and "sample" not in p.name.lower()
    )


def _carry_subs(vid: Path, folder: Path, base: str, op, moved: list[str]) -> None:
    """Move/copy sidecar subs that belong to THIS video (strict stem match, so a
    season pack sharing one folder does not cross-wire subtitles between episodes)."""
    for sib in vid.parent.iterdir():
        if sib.suffix.lower() not in SUB_EXT or not sib.is_file():
            continue
        if not sib.stem.lower().startswith(vid.stem.lower()):
            continue
        lang = ""
        m = re.search(r"\.([a-z]{2,3})(\.forced)?" + re.escape(sib.suffix) + r"$", sib.name, re.I)
        if m:
            lang = "." + m.group(1).lower() + (m.group(2) or "")
        suffix = lang or ".und"
        dest_sub = str(folder / (base + suffix + sib.suffix.lower()))
        op(str(sib), dest_sub)
        moved.append(dest_sub)


def import_download(path: str, title_hint: str | None = None, kind_hint: str = "auto",
                    copy: bool = False) -> dict:
    """File a finished download into the library. Unlike import_file this handles a
    multi-episode season pack: every episode video is placed as Title - SxxExx.ext.
    A movie is filed as Title (Year), joined first when it comes in parts (join.py).
    "left_behind" lists the videos that stayed in the download. Returns a result dict
    with every imported path so the caller can subtitle each one."""
    src = Path(path)
    vids = _video_files(src)
    if not vids:
        raise ValueError(f"no video file found under {path}")

    ident = identify(path, title_hint, kind_hint)
    if kind_hint == "movie":
        ident.kind = "movie"
    elif kind_hint in ("show", "episode"):
        ident.kind = "episode"

    op = shutil.copy2 if copy else shutil.move
    moved: list[str] = []
    imported: list[str] = []
    skipped: list[str] = []
    joined: list[str] = []

    if ident.kind == "movie":
        folder, dest, files = _file_movie(vids, ident, op)
        moved.append(dest)
        imported.append(dest)
        if len(files) > 1:
            joined = [f.name for f in files]
        else:
            _carry_subs(files[0], folder, folder.name, op, moved)
        library_path = str(folder)
    else:
        series = _safe(ident.title)
        library_path = str(Path(CFG.media_shows) / series)
        for vid in vids:
            g = guessit(vid.name)
            season = g.get("season") if isinstance(g.get("season"), int) else (ident.season or 1)
            ep = g.get("episode")
            if isinstance(ep, list):
                ep = ep[0] if ep else None
            if not isinstance(ep, int):
                skipped.append(vid.name)
                continue
            folder = Path(CFG.media_shows) / series / f"Season {season:02d}"
            base = f"{series} - S{season:02d}E{ep:02d}"
            if any(p.stem == base for p in _existing_videos(folder)):
                skipped.append(f"{vid.name} (already in library)")
                continue
            folder.mkdir(parents=True, exist_ok=True)
            dest = folder / f"{base}{vid.suffix.lower()}"
            op(str(vid), str(dest))
            moved.append(str(dest)); imported.append(str(dest))
            _carry_subs(vid, folder, base, op, moved)

    junk = clean_junk(str(src)) if src.is_dir() else []
    if src.is_dir():
        try:
            src.rmdir()
        except OSError:
            pass
    return {"library_path": library_path, "files": moved, "imported": imported,
            "skipped": skipped, "cleaned": junk, "joined": joined,
            "left_behind": _left_behind(src), "identity": ident.__dict__,
            "count": len(imported)}


def leftovers_note(res: dict, where: str) -> str:
    """What an import joined or did not take, for the owner ("" if nothing)."""
    lines = []
    if res.get("joined"):
        lines.append(f"  joined {len(res['joined'])} parts into one file: {', '.join(res['joined'])} "
                     f"(originals kept in {where})")
    rest = [f for f in res.get("left_behind") or [] if Path(f).name not in (res.get("joined") or [])]
    if rest:
        lines.append(f"  ⚠️ NOT imported, still in {where}: {', '.join(rest)}")
    return "\n".join(lines)
