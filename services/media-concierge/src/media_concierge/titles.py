"""The one answer to "is this the same title?".

Jellyfin, the arrs, release names and the owner all write titles their own way
(Mega-Jail / Mega Jail, Hana & Alice / Hana and Alice), so never compare them raw.
To tell *downloads* apart use the infohash, not the title.
"""
from __future__ import annotations

import re


def norm(title: str) -> str:
    """Title as plain words: case, punctuation and "&" folded."""
    t = (title or "").casefold().replace("&", " and ").replace("'", "").replace("’", "")
    return " ".join(re.sub(r"[\W_]+", " ", t).split())


def no_article(normed: str) -> str:
    return re.sub(r"^(?:the|a|an) (?=.)", "", normed)


def same(a: str, b: str) -> bool:
    """Equal up to case, punctuation and word breaks."""
    x, y = norm(a).replace(" ", ""), norm(b).replace(" ", "")
    return x == y if x or y else a.casefold() == b.casefold()   # e.g. "!!!"


def named(wanted: str, title: str, year: int | None = None) -> bool:
    """Whether `wanted` ("Name" or "Name (Year)") is this title."""
    return same(wanted, title) or (year is not None and same(wanted, f"{title} ({year})"))
