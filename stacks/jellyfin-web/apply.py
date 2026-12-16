"""Build the blacklodge Jellyfin web theme and set it as the server's Custom CSS.

Why a build step: the theme a browser uses is a per-device setting in Jellyfin 10.11
(localStorage `<userId>-appTheme`, default dark), so a theme picked on one device never
reaches the phone. Custom CSS (Dashboard > General > Branding) reaches every web client,
but Jellyfin injects it *before* the theme stylesheet, so a plain rule loses every tie
with the dark theme. So this script:

  1. fetches the server's own light theme (/web/themes/light/theme.css, matching the
     installed web version), swaps its cyan accent for the TV client's blue and makes
     its asset URLs absolute;
  2. appends theme.css (the TV client's look, see tv-launcher/static/jellyfin.html);
  3. adds `:not(.j_)` to every selector (one extra class of specificity: the same
     rules, but they now beat the dark theme's identical selectors);
  4. POSTs the result as Branding.CustomCss (other branding fields kept).

    uv run --no-sync python stacks/jellyfin-web/apply.py            # build + apply
    uv run --no-sync python stacks/jellyfin-web/apply.py --dry-run  # print the CSS
    uv run --no-sync python stacks/jellyfin-web/apply.py --off      # clear Custom CSS

Needs JELLYFIN_URL / JELLYFIN_API_KEY (env, else services/media-concierge/.env).
Re-run after a Jellyfin upgrade (the light theme's asset hashes change).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
BOOST = ":not(.j_)"
# Jellyfin's accent -> the TV client's gel blue
RECOLOR = [("#00a4dc", "#3f83e4"), ("rgba(0,164,220,", "rgba(63,131,228,")]
# a pseudo-element (and pseudo-classes after it) must stay at the end of a selector
_PSEUDO_EL = re.compile(r"(::?(?:before|after|first-line|first-letter|placeholder|selection|"
                        r"marker|backdrop)|::[\w-]+)((?::[\w-]+(?:\([^)]*\))?)*)$")


def _split_top(s: str, sep: str = ",") -> list[str]:
    """Split on `sep` outside parentheses/brackets."""
    out, depth, cur = [], 0, ""
    for ch in s:
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth -= 1
        if ch == sep and depth == 0:
            out.append(cur)
            cur = ""
        else:
            cur += ch
    out.append(cur)
    return out


def boost_selector(sel: str) -> str:
    sel = sel.strip()
    # a bare `*` stays weak: boosted, `*{scrollbar-width:thin}` beat Jellyfin's
    # `.hiddenScrollX{scrollbar-width:none}` and drew bars under every phone row
    if not sel or sel == "*" or sel.endswith(BOOST):
        return sel
    m = _PSEUDO_EL.search(sel)
    if m:
        head = sel[:m.start()]
        if not head or head[-1] in " >+~":
            head += "*"
        return head + BOOST + m.group(0)
    return sel + BOOST


def _blocks(css: str):
    """Yield (prelude, body) for each top-level block; body is raw text."""
    i, n = 0, len(css)
    while i < n:
        j = css.find("{", i)
        if j < 0:
            return
        depth, k = 1, j + 1
        while k < n and depth:
            if css[k] == "{":
                depth += 1
            elif css[k] == "}":
                depth -= 1
            k += 1
        yield css[i:j].strip(), css[j + 1:k - 1]
        i = k


def boost(css: str) -> str:
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL)
    out = []
    for prelude, body in _blocks(css):
        if prelude.startswith(("@media", "@supports")):
            out.append(prelude + "{" + boost(body) + "}")
        elif prelude.startswith("@"):  # keyframes, font-face: leave alone
            out.append(prelude + "{" + body + "}")
        else:
            sels = ",".join(boost_selector(s) for s in _split_top(prelude))
            out.append(sels + "{" + body.strip() + "}")
    return "\n".join(out)


def light_theme(base: str) -> str:
    with urllib.request.urlopen(base + "/web/themes/light/theme.css", timeout=30) as r:
        css = r.read().decode()
    for a, b in RECOLOR:
        css = css.replace(a, b)
    return css.replace("url(../../", "url(/web/")


def build(base: str) -> str:
    return ("/* blacklodge theme: built by homelab stacks/jellyfin-web/apply.py; edit theme.css there */\n"
            + boost(light_theme(base)) + "\n" + boost((HERE / "theme.css").read_text()))


def _creds() -> tuple[str, str]:
    url, key = os.environ.get("JELLYFIN_URL"), os.environ.get("JELLYFIN_API_KEY")
    if not (url and key):
        from homelab_core.config import load_env
        env = load_env(HERE.parents[1] / "services" / "media-concierge" / ".env")
        url, key = url or env.get("JELLYFIN_URL"), key or env.get("JELLYFIN_API_KEY")
    if not (url and key):
        sys.exit("need JELLYFIN_URL and JELLYFIN_API_KEY")
    return url.rstrip("/"), key


def _api(base: str, key: str, path: str, body: dict | None = None):
    req = urllib.request.Request(base + path, headers={"X-Emby-Token": key, "Content-Type": "application/json"},
                                 data=json.dumps(body).encode() if body is not None else None,
                                 method="POST" if body is not None else "GET")
    with urllib.request.urlopen(req, timeout=30) as r:
        data = r.read()
    return json.loads(data) if data else None


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--off", action="store_true")
    a = ap.parse_args()
    base, key = _creds()
    css = "" if a.off else build(base)
    if a.dry_run:
        print(css)
        return
    branding = _api(base, key, "/System/Configuration/branding")
    branding["CustomCss"] = css
    _api(base, key, "/System/Configuration/branding", branding)
    print(f"Custom CSS {'cleared' if a.off else f'set ({len(css)} bytes)'}; reload the web client")


if __name__ == "__main__":
    main()
