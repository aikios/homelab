"""Keypress latency in the TV page under Chromium 72 (CPU throttled), via ui_capture's
proxy + Chrome: keydown -> next frame, on home, the movies grid and an episode list.
Same setup as ui_capture.py (see SPEC.md); run from a copy of scripts/ + static/:

    uv run --with websocket-client python scripts/ui_bench.py \
      --chrome ~/ui-harness/chromium/r609904/chrome-linux/chrome --env ~/ui-harness/jf.env

2026-12-15 (rate 6, vega): episodes 33 -> 5 ms, movies 12 -> 6 ms median once arrow
keys stopped rebuilding the grid. Vega throttled is not the TV: the page's own
/perf reports (state/http.log) are the real numbers.
"""
import argparse
import statistics
import threading
import time
from pathlib import Path

import ui_capture as uc

HOOK = """(function () { window.__lat = []; window.__imgs = []; if (window.__hooked) return; window.__hooked = 1;
  document.addEventListener('keydown', function () { var t = performance.now();
    var n0 = performance.getEntriesByType('resource').filter(function (e) { return /Images/.test(e.name); }).length;
    requestAnimationFrame(function () { setTimeout(function () { __lat.push(performance.now() - t);
      setTimeout(function () { __imgs.push(performance.getEntriesByType('resource').filter(function (e) { return /Images/.test(e.name); }).length - n0); }, 250);
    }, 0); }); }, true); })()"""

def measure(c, keys, gap=0.45):
    c.js(HOOK, wait=False)
    for k in keys:
        c.key(k, settle=gap)
    time.sleep(0.6)
    lat, imgs = c.js("__lat"), c.js("__imgs")
    return lat, imgs

def summary(name, lat, imgs):
    s = sorted(lat)
    print(f"{name:12} n={len(s)} median={statistics.median(s):6.1f} ms  p90={s[int(len(s)*0.9)-1]:6.1f} ms  max={s[-1]:6.1f} ms  img-requests/key={sum(imgs)/len(imgs):.1f}")

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--chrome", required=True); ap.add_argument("--env", required=True)
    ap.add_argument("--cache", default=str(Path.home() / "ui-harness" / "cache"))
    ap.add_argument("--rate", type=float, default=6)
    a = ap.parse_args()
    env = dict(kv.split("=", 1) for kv in Path(a.env).read_text().split() if "=" in kv)
    srv = uc.Proxy(env, Path(a.cache))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    c = uc.Chrome(a.chrome)
    try:
        c.call("Emulation.setCPUThrottlingRate", rate=a.rate)
        c.goto(uc.jf_url(base, env), settle=1.0); c.wait_for("items.length > 0"); time.sleep(1)
        summary("home", *measure(c, ["ArrowRight", "ArrowLeft"] * 4))
        uc.open_view(c, "movies")
        summary("movies", *measure(c, ["ArrowRight"] * 5 + ["ArrowDown", "ArrowLeft"] * 3 + ["ArrowUp"] * 2))
        c.goto(uc.jf_url(base, env), settle=1.0); c.wait_for("items.length > 0"); time.sleep(1)
        uc.open_view(c, "tvshows")
        c.js("openItem(items[sel])", wait=False); c.wait_for("stack.length > 1 && grid.querySelectorAll('img').length > 0"); time.sleep(1.5)
        c.js("openItem(items[0])", wait=False); c.wait_for("stack.length > 2 && grid.querySelectorAll('img').length > 0"); time.sleep(2.5)
        summary("episodes", *measure(c, ["ArrowDown"] * 10 + ["ArrowUp"] * 4))
        print("sel check:", c.js("[sel, grid.querySelectorAll('.sel').length, grid.children[sel].classList.contains('sel')]"))
        t = time.time(); c.key("Escape", settle=0); c.wait_for("stack.length === 2"); print(f"back->seasons {1000*(time.time()-t):.0f} ms (incl. CDP)")
    finally:
        c.close(); srv.shutdown()


if __name__ == "__main__":
    main()
