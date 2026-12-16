# jellyfin-web

Jellyfin's web client (browser and the phone apps, which wrap it) restyled to match
the TV client (`services/tv-launcher/static/jellyfin.html`): light pinstriped page,
brushed-aqua top bar, gel-blue buttons and progress bars, rounded posters.

Not a container: it is the server's **Custom CSS** (Dashboard > General > Branding),
which every web client loads. `theme.css` is the source; `apply.py` builds the final CSS
and sets it through the API.

    uv run --no-sync python stacks/jellyfin-web/apply.py            # build + set
    uv run --no-sync python stacks/jellyfin-web/apply.py --dry-run  # print, change nothing
    uv run --no-sync python stacks/jellyfin-web/apply.py --off      # back to stock

Reload the page (or restart the phone app) to see a change. Re-run after a Jellyfin
upgrade.

Why a build step:
- The theme picker is a per-device setting (localStorage), default dark, so a theme
  picked once never reaches the phone. Custom CSS reaches every client.
- Jellyfin inserts Custom CSS *before* the theme stylesheet, so a plain rule loses every
  tie. apply.py fetches the server's own light theme, swaps its cyan for the TV blue,
  appends theme.css, and adds `:not(.j_)` to every selector (one more class of
  specificity) so the result wins over whichever theme a device has picked.
- The bare `*` selector is left alone: boosted, `*{scrollbar-width:thin}` beat
  Jellyfin's `.hiddenScrollX` and drew a scrollbar under every phone row.
- Header rules skip `.semiTransparent`, the header shown over a playing video.

Jellyfin Enhanced poster badges (plugin config + the user's settings, not in this
folder) were trimmed to resolution, critic/community score on movies and series, and
"Just Added"/"New Release"; the config before that is in
`~/je-config-backup-2026-12-16.json` on blacklodge.
