"""A movie that comes as several files (2026-12-27).

R.O.D - Read or Die is one film to TMDB but was released as OVA 1-3. The import kept
the biggest file, so the library got the last third filed as the whole film, and the
other two were left in downloads without a word. Now, for a movie download:

* the biggest file is about as long as the film: it is the film, the rest are extras;
* several files of similar size, numbered 1..n, that add up to the film's runtime:
  its parts, joined into one file without re-encoding;
* anything else with files of similar size (a trilogy pack, two cuts): the owner is
  asked and nothing moves.

One file, not Jellyfin's `-part1`/`-part2` names: the TV page plays only the first part
and marks the movie watched at the end of it (which starts the watched-cleanup clock),
and the transcoder sees only the first part.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from .config import CFG

SIMILAR = 0.5          # of the biggest file's size: could be another part, not an extra
WHOLE = 0.75           # of the film's runtime: a file this long is the film
TOLERANCE = 0.25       # parts may add up to this much more or less (repeated credits)
TEXT_SUBS = {"subrip", "srt", "ass", "ssa", "mov_text", "webvtt", "text"}
_VIDEO_KEYS = ("index", "codec_name", "width", "height", "pix_fmt", "r_frame_rate",
               "extradata_hash")
_AUDIO_KEYS = ("index", "codec_name", "sample_rate", "channels", "extradata_hash")


class PartsError(ValueError):
    """The download can't be filed as one movie without the owner's say."""


def probe(path: Path) -> dict:
    r = subprocess.run([CFG.ffprobe, "-v", "error", "-show_data_hash", "sha256",
                        "-show_streams", "-show_format", "-of", "json", str(path)],
                       capture_output=True, text=True, check=False, timeout=120)
    if r.returncode != 0:
        raise PartsError(f"can't read {path.name}: {r.stderr.strip()[-200:]}")
    return json.loads(r.stdout)


def duration(path: Path) -> float:
    return float(probe(path).get("format", {}).get("duration") or 0)


def in_order(vids: list[Path]) -> list[Path] | None:
    """The files as parts 1..n, when their names differ in one number and nothing else."""
    split = [re.split(r"(\d+)", v.stem.casefold()) for v in vids]
    if len({len(s) for s in split}) != 1:
        return None
    differ = [i for i in range(len(split[0])) if len({s[i] for s in split}) > 1]
    if len(differ) != 1 or differ[0] % 2 == 0:  # odd positions are the numbers
        return None
    numbered = sorted((int(s[differ[0]]), v) for s, v in zip(split, vids, strict=True))
    if [n for n, _ in numbered] != list(range(1, len(vids) + 1)):
        return None
    return [v for _, v in numbered]


def _mins(secs: float) -> str:
    return f"{secs / 60:.0f} min"


def movie_files(vids: list[Path], runtime_min: int | None) -> list[Path]:
    """Which of a movie download's videos make up the film: [the film], or its parts in
    order. Raises PartsError when that isn't clear."""
    biggest = max(vids, key=lambda p: p.stat().st_size)
    similar = [v for v in vids if v.stat().st_size >= SIMILAR * biggest.stat().st_size]
    if len(similar) == 1:
        return [biggest]
    lengths = {v: duration(v) for v in similar}
    listing = ", ".join(f"{v.name} ({_mins(lengths[v])})" for v in similar)
    if not runtime_min:
        raise PartsError(f"{len(similar)} videos of similar size and no known runtime to "
                         f"tell parts from separate films: {listing}")
    film = runtime_min * 60
    whole = [v for v in similar if lengths[v] >= WHOLE * film]
    if whole == [biggest]:
        return [biggest]
    if not whole and abs(sum(lengths.values()) - film) <= TOLERANCE * film:
        parts = in_order(similar)
        if parts:
            return parts
        raise PartsError(f"looks like one film in {len(similar)} parts, but the names don't "
                         f"give the order: {listing}")
    raise PartsError(f"{len(similar)} videos of similar size that don't add up to one "
                     f"{runtime_min} min film: {listing}")


def _layout(info: dict) -> tuple:
    """What has to be the same in every part for a copy to play through."""
    out = []
    for s in info["streams"]:
        kind = s.get("codec_type")
        if kind == "video" and not (s.get("disposition") or {}).get("attached_pic"):
            out.append(tuple(s.get(k) for k in _VIDEO_KEYS))
        elif kind == "audio":
            lang = (s.get("tags") or {}).get("language")
            out.append((*(s.get(k) for k in _AUDIO_KEYS), lang))
    return tuple(out)


def _run(cmd: list[str]) -> None:
    r = subprocess.run([CFG.ffmpeg, "-v", "error", "-nostdin", "-y", *cmd],
                       capture_output=True, text=True, check=False, timeout=3600)
    if r.returncode != 0:
        raise PartsError(f"joining failed: {r.stderr.strip()[-300:]}")


def _text_subs(info: dict) -> list[dict]:
    return [s for s in info["streams"] if s.get("codec_type") == "subtitle"
            and s.get("codec_name") in TEXT_SUBS]


def _sub_key(s: dict) -> tuple:
    tags = s.get("tags") or {}
    return (tags.get("language") or "und", tags.get("title") or "",
            bool((s.get("disposition") or {}).get("forced")))


def join(parts: list[Path], dest: Path) -> None:
    """Write the parts as one .mkv at `dest`: video and audio copied, plus the text
    subtitles every part has. The parts are only read. `dest` appears complete or not
    at all."""
    infos = [probe(p) for p in parts]
    if len({_layout(i) for i in infos}) != 1:
        raise PartsError("the parts are encoded differently, so they can't be joined "
                         "without re-encoding: " + ", ".join(p.name for p in parts))
    need = 2 * sum(p.stat().st_size for p in parts)
    if shutil.disk_usage(dest.parent).free < need + CFG.min_free_gb * 1024 ** 3:
        raise PartsError(f"joining the parts needs {need / 1024 ** 3:.1f} GB free "
                         f"above the {CFG.min_free_gb} GB floor")
    subs = [{_sub_key(s): s for s in _text_subs(i)} for i in infos]
    common = [k for k in subs[0] if all(k in s for s in subs)]
    av = [s for s in infos[0]["streams"] if s.get("codec_type") == "audio"
          or (s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic"))]
    # a dot directory beside the target: same filesystem, and Jellyfin skips it
    with tempfile.TemporaryDirectory(prefix=".join-", dir=dest.parent) as tmp:
        # same streams in the same order in every part, which the concat demuxer needs
        for n, p in enumerate(parts):
            args = ["-i", str(p)]
            for s in av:
                args += ["-map", f"0:{s['index']}"]
            for k in common:
                args += ["-map", f"0:{subs[n][k]['index']}"]
            _run([*args, "-c", "copy", "-c:s", "ass", "-map_chapters", "-1",
                  str(Path(tmp) / f"{n}.mkv")])
        listing = Path(tmp) / "list.txt"
        listing.write_text("".join(f"file '{n}.mkv'\n" for n in range(len(parts))))
        out = Path(tmp) / "joined.mkv"
        # the demuxer drops language and title tags: take them from the first part
        _run(["-f", "concat", "-i", str(listing), "-i", str(Path(tmp) / "0.mkv"),
              "-map", "0", "-c", "copy", "-map_metadata", "1",
              *(a for n in range(len(av) + len(common))
                for a in (f"-map_metadata:s:{n}", f"1:s:{n}")),
              "-metadata", "title=", str(out)])
        want = sum(float(i["format"]["duration"]) for i in infos)
        got = duration(out)
        if abs(got - want) > 2 * len(parts):
            raise PartsError(f"joined file is {_mins(got)}, expected {_mins(want)}")
        out.replace(dest)
