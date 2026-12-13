#!/usr/bin/env python3
"""Wire FlareSolverr into Prowlarr and add the Cloudflare-protected indexers.

Idempotent. Adds:
  - indexer proxy "FlareSolverr" -> http://flaresolverr:8191, tag `flare`
  - indexer EZTV with that tag (1337x was removed 2026-12-12: it had timed
    out on every test since 2026-11-02, even through FlareSolverr)
"""
from __future__ import annotations

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))
from media_concierge.clients.arr import Prowlarr

FLARE_URL = "http://flaresolverr:8191"
TAG = "flare"
CF_INDEXERS = ["EZTV"]


def get_or_make_tag(p: Prowlarr) -> int:
    for t in p._j("GET", "/tag"):
        if t["label"] == TAG:
            return t["id"]
    return p._j("POST", "/tag", json={"label": TAG})["id"]


def ensure_proxy(p: Prowlarr, tag_id: int) -> None:
    existing = p._j("GET", "/indexerproxy")
    if any(x["name"] == "FlareSolverr" for x in existing):
        print("  proxy FlareSolverr: already present")
        return
    schema = p._j("GET", "/indexerproxy/schema")
    fs = next(x for x in schema if x["implementation"] == "FlareSolverr")
    body = dict(fs)
    body["name"] = "FlareSolverr"
    body["tags"] = [tag_id]
    for f in body["fields"]:
        if f["name"] == "host":
            f["value"] = FLARE_URL
        if f["name"] == "requestTimeout":
            f["value"] = 60
    p._j("POST", "/indexerproxy", json=body)
    print("  proxy FlareSolverr: ADDED ->", FLARE_URL)


def add_indexers(p: Prowlarr, tag_id: int) -> None:
    have = {i["name"].lower() for i in p.indexers()}
    schema = {s["name"].lower(): s for s in p._j("GET", "/indexer/schema")}
    app_id = p._j("GET", "/appprofile")[0]["id"]
    for name in CF_INDEXERS:
        if name.lower() in have:
            print(f"  indexer {name}: already present")
            continue
        s = schema.get(name.lower())
        if not s:
            print(f"  indexer {name}: no schema, skip")
            continue
        body = dict(s)
        body["name"] = name
        body["enable"] = True
        body["appProfileId"] = app_id
        body["tags"] = [tag_id]
        for f in body.get("fields", []):
            if f.get("value") in (None, "") and f.get("selectOptions"):
                f["value"] = f["selectOptions"][0]["value"]
        try:
            p._j("POST", "/indexer", json=body)
            print(f"  indexer {name}: ADDED (via FlareSolverr)")
        except Exception as e:  # noqa: BLE001
            print(f"  indexer {name}: FAILED -> {str(e)[:250]}")


def main() -> None:
    p = Prowlarr()
    tag_id = get_or_make_tag(p)
    print(f"tag {TAG!r} id={tag_id}")
    ensure_proxy(p, tag_id)
    add_indexers(p, tag_id)
    print("\nfinal indexers:")
    for i in p.indexers():
        print(f"  {i['name']:<16} enable={i['enable']} tags={i.get('tags')}")


if __name__ == "__main__":
    main()
