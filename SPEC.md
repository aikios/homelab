# homelab — home server as code

A monorepo for everything running on a home server (and future
hosts): owner-built Python services formalized as reusable daemons, plus the
third-party app stacks captured as config.

## Goals
- One repo to reproduce the server on new hardware.
- Owner services become reusable packages (shared code instead of copy-paste).
- Clear, uniform deploy: `git clone` + `deploy/install.sh <service>` on any
  Linux host with systemd + uv.

## Decisions (2026-10-11, with the user)
- **Scope:** everything — owner Python services + third-party stacks as config.
- **Deploy model (hybrid):** owner Python services run on **systemd + uv** (no
  Docker — they need host integration: the shared `.env`, root-owned Home
  Assistant config reads, media files, local timers). Third-party
  apps (Jellyfin, *arr, Home Assistant, Matter, flaresolverr, jellyfin-mcp,
  openclaw) stay on their **official images**, versioned here as
  `docker-compose.yml` + `.env.example`.
- **Repo:** public GitHub (`github.com/<your-account>/homelab`), **hardened** —
  secrets stripped, gitleaks + push-protection, only `*.example` committed, real
  host inventory gitignored. (A public infra repo exposes the software inventory
  and network topology; we keep real IPs/IDs/tokens out of the tracked tree.)
- **Dev model:** commit on vega, deploy to the hosts over SSH with `deploy/ship.sh`; GitHub
  is a separate `git push` (see "Working on two hosts").

## Layout
```
homelab/
├── pyproject.toml          # uv workspace root (one lockfile for all services)
├── libs/core/              # homelab-core: shared code
│   └── src/homelab_core/   #   config, notify + ui (Discord), ha (location), state (JSON files), subtitles
├── services/               # owner-built Python daemons
│   ├── rain-notifier/      #   workspace members: src/, systemd/*, SPEC.md (was rain-alert)
│   ├── media-concierge/    #   (was mediabot)
│   ├── media-transcoder/   #   TV stack: workspace member (merged reencode-worker/-submit)
│   ├── stream-resolver/    #   TV stack: workspace member (was sports-api)
│   └── tv-launcher/        #   TV stack: workspace member (was tv-watch)
├── stacks/                 # third-party apps as config-as-code
│   └── <app>/docker-compose.yml + .env.example
├── deploy/
│   ├── install.sh          # per-host: migrate → uv sync → setup.sh → install+enable units
│   ├── ship.sh + apply.sh  # send commits to every host, restart what changed
│   ├── host-up.sh          # bring up everything the inventory assigns to a host
│   ├── harden.sh, smb-share.sh   # firewall/SSH hardening; tailnet-only home share
│   ├── migrate.py + renames.yml  # retire renamed services' old units, carry over .env/state
│   └── hosts/hosts.example.yml   # which services/stacks run on which host
└── .pre-commit-config.yaml # gitleaks
```

## Current state (checked 2026-12-29)
| Host | Owner services (systemd + uv) |
|---|---|
| blacklodge (Ubuntu 22.04, Python 3.10) | media-concierge (resident bot + 6-hourly housekeeping timer), rain-notifier (08:00), stream-resolver, tv-launcher, media-transcoder submit + notify |
| vega (Ubuntu 24.04, Python 3.12) | media-transcoder worker, stream-resolver (peer) |

Containers on blacklodge (docker compose, from `~/services/<stack>`): arr-stack (radarr,
sonarr, prowlarr, qbittorrent, gluetun, jellyseerr), jellyfin-mcp, flaresolverr,
matter-server, homeassistant. openclaw's config is kept here but it isn't running.
Jellyfin itself is a systemd service, not a container.

- ~~news-notifier~~ (was topic-watcher) — removed 2026-10-28 at the owner's request:
  not useful, and its 2s DM listener raced media-concierge for the same messages.
  media-concierge is now the only reader of the owner's DMs.
- ~~torrent-vpn~~: removed 2026-12-12. Mullvad used to run on the whole media host,
  with a watcher adding a qBittorrent kill switch, a Tailscale bypass and an mDNS route.
  Now only qBittorrent uses the VPN: it shares the network namespace of a gluetun
  container in arr-stack (Mullvad WireGuard, Dallas). Everything else, Tailscale
  included, uses the home line directly. The host's mullvad-daemon is disabled and masked
  (not uninstalled, and not logged out): gluetun reuses that device's WireGuard key
  ("Casual Hornet"), and the daemon would rotate the key if it ever ran again.
- Jellyfin: video transcoding is off for the user (`EnableVideoPlaybackTranscoding`).
  The A8-5545M transcodes 1080p at 0.85x real time, so remote clients must direct play.
  Audio transcoding and remuxing stay on.

Shared patterns, all in `libs/core`:
- Discord delivery: one bot token for all services, sent over a kept-alive HTTPS
  connection with an explicit `User-Agent` (Discord's Cloudflare returns 403
  `error code: 1010` to bare clients).
- Home Assistant home coordinates (root-owned `core.config`, needs sudo) as the
  single source of truth for location.
- env/secret loading from a shared, uncommitted `.env`.
- JSON state files: `state.JsonFile` (atomic writes, unreadable = default).

Host notes: timezone America/Chicago (systemd OnCalendar = local Central). `uv` at
`~/.local/bin/uv`, NOT on PATH over non-interactive ssh. Passwordless `sudo -n`.

## Security (public repo)
- Never commit: `.env`/secrets, runtime state, real host inventory (IPs/hostnames),
  owner Discord IDs, tokens. Only `*.example` files.
- gitleaks pre-commit hook; enable GitHub secret-scanning + push-protection.
- Tokens never on argv or in an env var visible in `ps` (curl: `-K -`, from stdin).
- Render user-provided / external text safely; validate inputs.

## Migration plan (done 2026-10; kept as history, old names included)
1. [x] Scaffold workspace + `libs/core` interfaces + `deploy/install.sh`.
2. [x] **Pilot: rain-alert.** Ported in; coords from `core.ha`, delivery via
       `core.notify`; runs from the repo on the server, verified live
       (`--dry-run`, `--force`, oneshot under systemd). Proved the pipeline.
3. [x] topic-watcher (resident 2s `--listen` loop + daily news timer). Ported in;
       `core.notify` grew channel-level primitives (open/send/fetch) to cover the
       listener. Deploy model settled: `uv sync --all-packages` + units run with
       `uv run --no-sync` (members coexist in one venv, no cross-eviction).
4. [x] mediabot (anthropic Tool Runner, resident). Faithful lift-and-shift into
       services/mediabot; shared creds moved to host-level `secrets/shared.env`,
       per-service keys in its own `.env`; runs from the repo on the server,
       verified live (Gateway connect as owner bot). Pre-existing ruff/ty debt
       left as-is (not introduced here).
5. [x] stacks/: exported all six compose projects (arr-stack, flaresolverr,
       homeassistant, jellyfin-mcp, matter-server, openclaw) with scrubbed
       `.env.example`s. A scoped `stacks/.gitignore` whitelists only compose +
       env-examples + docs, so no bind-mounted state/secret can be committed.
6. [x] hosts inventory (`deploy/hosts/hosts.local.yml`, gitignored) + one-command
       `deploy/host-up.sh [host]`: reads the inventory, runs `install.sh` for each
       assigned owner service and `docker compose up -d` for each assigned stack
       (skipping a stack whose `.env` isn't set yet). `_inventory.py` parses it.

## Decisions (later additions)
- **Discord UI layer (`core.ui`).** `Messenger` is the small *outbound* contract
  all services share (`send_dm` / `send`); `core.ui.Discord` is the REST
  backend (stdlib-only, lazy-cached DM channel) that the notifiers program against.
  Inbound is media-concierge's alone (Gateway events), so it's out of the contract. media-concierge's discord.py Gateway bot is
  the *other* backend of the same conceptual layer — intentionally not rewritten
  (its event loop isn't expressible as `Messenger`); it can present `Messenger` via
  a small adapter in its own package if ever wanted.

## TV stack (imported 2026-10-22, with the user)

A self-hosted streaming stack for a Vizio M55-D0 (Conjure webview / Chromium 72).
Everything the TV needs at runtime runs on **blacklodge**; **vega** is the GPU
re-encode worker + the stream-resolver extraction peer (blacklodge delegates `/prepare` to it,
falling back locally), and the TV keeps working with vega off.
This was the first **multi-host** import and the repo is now the single source of
truth for both hosts (each has its own `git` checkout; services run from it).

Flow: the TV loads `tv-launcher`'s client (`jellyfin.html`) from `:8099`; the Sports
tile calls `stream-resolver`, which drives headless Chromium to extract clean `.m3u8`
streams and proxies them with referer-spoofing; media the TV can't direct-play is
queued on blacklodge and re-encoded to h264 on vega by `media-transcoder`.

| Service | Host(s) | Unit | Runtime |
|---|---|---|---|
| stream-resolver | blacklodge :8100, vega :8098 | `stream-resolver.service` | workspace venv (playwright 1.64 + chromium via `scripts/setup.sh`) |
| tv-launcher | blacklodge | `tv-launcher.service` (watcher) + `tv-launcher-pages.service` (`:8099`) | workspace venv; systemd watchdog replaced the shell babysitter |
| media-transcoder | blacklodge (submit, notify), vega (worker) | `media-transcoder-{submit,notify,worker}` | workspace venv + ffmpeg (NVENC/VAAPI) on vega |

Conventions the TV stack breaks from the rest (on purpose):
- **No server address in the tree** — the payloads derive their API base from
  `location.hostname`; hosts/ports/keys come from each service's gitignored `.env`.
- **Extra gitignored secrets:** `tv-launcher/jf_url.txt` (Jellyfin auth params) and
  `tv-launcher/tv_token.json` (TV pairing token); `*.example` templates are committed.

Per-service SPEC.md has the details; `tv-launcher/SPEC.md` carries the client-deploy
runbook (edit page → commit → ship → cache-bust → `tv_launch.js launch`).

## Media storage on two hosts (2026-12-24, with the user)
One Jellyfin (blacklodge), two disks. vega exports `/srv/media` over NFSv4 to
blacklodge only (`/etc/exports.d/media.exports`, `all_squash` to uid 1000), and
blacklodge mounts it at `/media/vega`. Movies and Shows each have a folder on both
hosts; Radarr and Sonarr have both as root folders, blacklodge first.
- The fstab entry is `x-systemd.automount` + `softerr`: with vega off, reads fail
  after a timeout instead of hanging blacklodge or blocking its boot.
- Playback from vega goes through blacklodge. vega is on WiFi: 26 MB/s read,
  47 MB/s write measured over NFS.
- Move a title between hosts by changing its root folder in Radarr/Sonarr with
  "move files", so their database follows.
- media-concierge still files everything on blacklodge (first root folder, one
  directory per kind); choosing a host is not built yet.

## Host security and the Mac share (2026-12-28, with the user)
- `deploy/harden.sh` (safe to re-run, undoes itself after 5 minutes unless `--confirm`ed):
  key-only SSH, no root login, ufw default-deny, daily security updates, `.env` files 600.
  The server runs it with `--lan-all` (Home Assistant and the TV need LAN discovery); vega
  with `--lan 22/tcp --lan 8098/tcp --peer <server-ip>:2049/tcp`. The tailnet is always
  allowed. A new service on vega that the LAN must reach needs its port added there.
- Docker's published IPv4 ports bypass ufw, so they stay open to the LAN.
- No router ports are open or needed: the site goes public through an outbound tunnel.
- `deploy/smb-share.sh` shares vega's home folder over SMB, tailnet only, with keys and app
  credentials vetoed. The share has its own password (`sudo smbpasswd -a <user>`).

## Working on two hosts (2026-12-28, with the user)
One way: edit and commit on vega -> `deploy/ship.sh` -> each host's checkout (`apply.sh`).
- Not through GitHub, so unpublished work can be deployed. Hosts can't push to GitHub.
- `refs/homelab/deployed` on each host = last commit fully applied. A new host needs it set
  once (`git update-ref refs/homelab/deployed HEAD`) when its services run the current code.
- An encoding worker is not restarted (its claimed job would be orphaned); the next ship does it.
- Stacks are only reported: their live copies are outside the repo, apply those by hand.
- Unpublished branches: work in `git worktree add ../<dir> <branch>`, `ship.sh <branch>`.
  It is merged into the host's main, which therefore can be ahead of the public main.
- Edited on a host in an emergency? Commit there; the next ship lists it to cherry-pick here.

## Restructure (2026-10-26, agreed with the user; DONE same day, all verified live)
All steps below are complete on both hosts. Old names survive only in
`deploy/renames.yml` (kept so a stale checkout can still migrate) and in history.
Goal: keep `services/` **flat**, with one naming scheme where every name reads as
a service and says what it does.

### Naming scheme
Every service is `<what it works on>-<what it does>`, kebab-case, and the second
part is always an agent noun for the job (`-notifier`, `-resolver`, …), never the
implementation shape (no `-api`, `-bot`, `-app`).

| now                               | new                | what it does                                                        |
|-----------------------------------|--------------------|---------------------------------------------------------------------|
| rain-alert                        | `rain-notifier`    | morning forecast check; DMs to bring the patio chair in             |
| topic-watcher                     | `news-notifier`    | daily news digest for chat-managed watched topics                   |
| mediabot                          | `media-concierge`  | Discord assistant: find, download, organize, subtitle media         |
| sports-api                        | `stream-resolver`  | resolves working live sports streams and relays them to the TV      |
| tv-watch                          | `tv-launcher`      | serves the TV client pages and opens them when the TV turns on      |
| reencode-worker + reencode-submit | `media-transcoder` | re-encodes library files the TV can't play, on the GPU host         |

That one name is derived everywhere, no exceptions:
- dir `services/<name>/`, distribution `<name>`, package `<name_snake>`
- systemd: `<name>.service`, or `<name>-<cmd>.{service,timer,path}` when a service
  has several units. **Every unit starts with its service name.**
- env: every service-specific setting is `<NAME_SNAKE_UPPER>_*` (incl. all of
  mediabot's tunables). Third-party creds/URLs keep their vendor names
  (`JELLYFIN_URL`, `QBIT_USER`, `DISCORD_BOT_TOKEN`, …).
- runtime state in `services/<name>/state/` (gitignored).

Every service has the same layout:
```
services/<name>/
  pyproject.toml        workspace member; [project.scripts] <name>[-<cmd>]
  src/<name_snake>/     __main__.py + modules
  systemd/              <name>[-<cmd>].{service,timer,path}
  tests/
  scripts/              dev/ops tools (bench, checks, one-offs)
  static/               files served to a device (tv-launcher only)
  .env.example  SPEC.md
```
All services become uv workspace members: the root `exclude` list, the dedicated
`~/.venvs/sports`, `requirements.txt` and `bootstrap.sh` go away (playwright joins
the shared venv; install.sh runs `playwright install chromium` for
stream-resolver). Validate on both hosts before relying on it.

### Units after the rename
- rain-notifier.{service,timer}
- news-notifier.{service,timer}, news-notifier-listen.service
- media-concierge.service, media-concierge-trash.{service,timer}
- stream-resolver.service (both hosts)
- tv-launcher.service
- media-transcoder-worker.service (GPU host), media-transcoder-submit.{service,timer},
  media-transcoder-notify.{service,path}

Also: `tv_pwn.js` -> `tv_launch.js`; `payloads/` -> `static/`, `bin/`+`launcher/` ->
`scripts/`; `farm_core`/`farm_submit`/`farm_notify`/`reencode_worker` -> modules
`core`/`submit`/`notify`/`worker` of one `media_transcoder` package (the shared
queue code stops being split across two dirs); mediabot drops its duplicate
README.md (SPEC.md is the doc); `services/.gitkeep` goes.
Env renames: `SPORTS_*` -> `STREAM_RESOLVER_*`, `FARM_*` -> `MEDIA_TRANSCODER_*`,
`TV_HOST`/`PAYLOAD_PORT` -> `TV_LAUNCHER_*`, mediabot tunables (`SUBS_*`, `QBMON_*`,
`COST_*`, ...) -> `MEDIA_CONCIERGE_*`, topic-watcher -> `NEWS_NOTIFIER_*`,
`RAIN_ALERT_*` -> `RAIN_NOTIFIER_*`.
External paths keep working: the TV URL (`:8099/jellyfin.html`) and the queue dir
`~/reencode_farm` are unchanged (renaming the queue dir would need a coordinated
two-host move for no user-visible gain).

### Migration (one service per branch, each verified live before the next)
0. `install.sh` learns renames: a `deploy/renames` map (old unit -> new) so it
   stops/disables/removes the old unit when installing the new one; per-host
   `.env` key renames via a small script (keys only, values never printed).
1. media-transcoder: GPU-host worker first, then submit/notify; synthetic job.
2. stream-resolver: package + scripts/; vega first (blacklodge delegates to it).
3. tv-launcher: payload server + watcher; `curl :8099/jellyfin.html`, on-TV check.
4. news-notifier: listener + timer; test a chat command and a run.
5. rain-notifier: timer; manual run.
6. media-concierge: last (most live); bot reconnects, one agent turn.
7. Docs + cleanup: root SPEC/README/CLAUDE.md, `hosts.example.yml`, memory; retire
   `~/services/{rain-alert,topic-watcher,mediabot}`, `~/vizio_watch` (copy
   `jf_url.txt` out first: it was the only backup on 2026-10-26) and vega's
   `~/vizio_recon/scratchpad`.

## One path per job (2026-12-29, with the user)
media-concierge had grown several versions of the same jobs, each with its own gaps: three
ways to delete a title, four to add one, three ways to compare titles. Each job now has one
module that every caller uses (table in CLAUDE.md, reasons in media-concierge's SPEC):
callers choose *what*, the module decides *how* and checks that it worked.
Left apart on purpose: media-transcoder's few Jellyfin calls (stdlib, two hosts); sharing
media-concierge's client would tie the two services together.

## Jellyfin web look (2026-12-16, with the user)
- The web client and phone apps match the TV client: `stacks/jellyfin-web/` (theme.css,
  built and set as Branding Custom CSS by apply.py; why the selectors are boosted is in
  its README). Self-hosted, no external theme or CDN.
- Poster badges (Jellyfin Enhanced): only resolution, critic/community score on movies
  and series, and Just Added / New Release. Set in the plugin config and the user's
  JE settings; backup of the previous plugin config at `~/je-config-backup-2026-12-16.json`.

## Open / to decide later
- **Rotate the Jellyfin API key** — it sat hardcoded in the pre-import reencode
  scripts (plaintext on two hosts); treat as exposed now that history is clean.
- **stream-resolver** carries pre-existing ruff (65) / ty (7) debt (defensive-scraper blind excepts, %-format, a stdlib
  handler override) — unchanged by the restructure; its own cleanup pass.
- vega has the full workspace venv (`uv sync --all-packages`) though it only runs
  stream-resolver + the media-transcoder worker — harmless, revisit if it bloats.
- Clean up media-concierge's pre-existing ruff (36) / ty (18) findings — noqa-code drift
  vs current ruff + intentional patterns (SLF001, defensive BLE001/S110). Separate
  from the migration; touches live code.
- Secret scanning sub-toggles (non-provider patterns, validity checks): GitHub Settings →
  Code security, if wanted.
- LICENSE and repo topics for the public repo.
- Optional `Messenger` adapter for media-concierge's discord.py bot.
- Secret delivery beyond `.env` per host (sops/age?) if hosts multiply.
- Whether to add Dockerfiles for the self-contained Python services (rain-notifier,
  media-transcoder) for image-based portability — not needed now.
- Extracting a generic, host-free public "service template" repo for showcasing.
