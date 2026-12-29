# stacks

Third-party apps that run as containers, captured as **config** (not code): each
app gets a directory with a `docker-compose.yml` and, where it has secrets, a
scrubbed `.env.example`. Real `.env` files and all bind-mounted `config/`/`data/`/
state are gitignored (see `.gitignore` here — only compose, `*.env.example`, and
docs are tracked), so a fresh host can recreate the stack without exposing secrets
or bulky state.

On the current server the live copies are in `~/services/<app>`, not in this checkout:
apply a change here to that copy by hand. openclaw is kept as config only; it isn't
running (2026-12-29).

## Stacks
- **arr-stack** — radarr, sonarr, prowlarr, qbittorrent, gluetun, jellyseerr
  (linuxserver.io + jellyseerr images). Each app keeps its config in a sibling
  bind mount; `/media` is mounted for library + downloads. Radarr and Sonarr mount it
  `rslave` so the on-demand NFS mount at `/media/vega` shows up inside them. `.env.example` records
  the credential surface (the apps generate their own API keys on first run).
  **qBittorrent is VPN-only.** It runs with `network_mode: service:gluetun`, so
  its only route out is gluetun's Mullvad WireGuard tunnel (`SERVER_CITIES=Dallas TX`),
  and gluetun's firewall drops everything else. Tested 2026-12-12: with the tunnel
  down, qBittorrent reached neither the internet nor the LAN, and gluetun reconnected
  within about 40 s. gluetun publishes the WebUI (8080) and carries the `qbittorrent`
  network alias, so the arrs' `qbittorrent:8080` still resolves. No inbound peer port:
  Mullvad has no port forwarding. Keys come from `.env` (`WIREGUARD_PRIVATE_KEY`,
  `WIREGUARD_ADDRESSES`; keep it mode 600). Recreating gluetun breaks qBittorrent's
  namespace, so bring them up together (`docker compose up -d gluetun qbittorrent`).
  When gluetun rebuilds the tunnel (failed health check), qBittorrent loses the
  network until restarted (DHT stuck at 0). media-concierge's poller restarts it
  (`vpn_heal.py`, at most once per 5 min). qBittorrent is bound to `tun0`.
- **flaresolverr** — Cloudflare-challenge solver for prowlarr indexers; joins the
  arr-stack network (`arr-stack_default`, external). Only EZTV (tag `flare`) uses
  it now; without it EZTV fails ("blocked by CloudFlare Protection"). 1337x was
  removed 2026-12-12 (timing out since 2026-11-02); its Prowlarr definition is
  saved beside the live stack as `prowlarr-1337x-removed-2026-12-12.json`.
- **jellyfin-mcp** — read-only MCP server over Jellyfin; `JELLYFIN_MCP_TOKEN`
  gates HTTP access.
- **matter-server** — Matter/Thread controller for Home Assistant (`host`
  network, dbus mount).
- **homeassistant** — Home Assistant (`host` network, `privileged`); all state in
  `./config`. See its README for the portability rationale + migration steps.
- **openclaw** — openclaw gateway + cli (prebuilt `openclaw:local` image).
- **jellyfin-web** — not a container: the Jellyfin web/phone client's look (the TV
  client's aqua style), set as the server's Custom CSS by `apply.py`. See its README.

## Recreate a stack on a host
```sh
cd stacks/<app>
cp .env.example .env     # where present; fill in real values
docker compose up -d
```
Bring the arr-stack up before flaresolverr (which joins its network).
