# homelab — working rules

This repo is **homelab as code**: public at `github.com/aikios/homelab`. SPEC.md has the
architecture and decisions; each service has its own SPEC.md (read it before changing one,
update it in the same commit). **Develop and commit on vega; blacklodge is deploy-only**
(don't edit or commit in its checkout). `deploy/ship.sh` sends committed work to every
host over ssh and restarts what changed (`-n` = plan only, `-y` = don't ask); `git push`
to GitHub is separate, so ask before it. Services run from each host's checkout, so on vega
an edit is live at the next restart. Change one service at a time and verify it live
before starting the next.

## Hard rules
- Service names follow `<subject>-<doer>` (SPEC.md "Restructure"): one name for the
  dir, package, units (`<name>[-<cmd>]`) and env prefix (`<NAME>_`). Renames go
  through `deploy/renames.yml`; never `git mv` a whole live service dir (it drags the
  gitignored .env/state along) — move tracked files and let migrate.py do the rest.
- NEVER add a Claude co-author trailer to commits (no `Co-Authored-By: Claude ...`).
- Secrets never on argv or in an env var visible to `ps`. Discord goes through
  `homelab_core.notify` (token only in a request header); a shell `curl` takes its token
  from stdin (`-K -`).
- The repo is PUBLIC. Never commit secrets, tokens, real hostnames/IPs, or owner Discord
  IDs — only `*.example` files. Real values go in gitignored `.env` /
  `deploy/hosts/*.local.yml`. gitleaks runs as a pre-commit hook
  (`uvx pre-commit install` enables it in a fresh clone).
- The stream-resolver **source site is a secret**: never name it (domain, brand, or
  title strings) in code, docs, tests, or commit messages. It lives only in the
  gitignored `services/stream-resolver/.env` as `STREAM_RESOLVER_SOURCE_URL`.

## One place per job — extend these, don't write a second copy
| Job | Where |
|---|---|
| Titles leaving the library (bot, housekeeping, reclaim) | `media_concierge/removal.py` |
| Titles entering it (grab, magnet, file on disk, self-heal): subs, scan, check | `media_concierge/intake.py` |
| Which server a title is on or goes to; is that server up | `media_concierge/storage.py` |
| "Is this the same title?" | `media_concierge/titles.py`; tell downloads apart by infohash |
| Scan Jellyfin and wait for the result | `media_concierge/clients/jellyfin.py` `scan_until` |
| Trash (put, empty) | `media_concierge/trash.py` |
| JSON state files | `homelab_core.state.JsonFile` |
| Discord DMs from a service | `homelab_core.notify` / `homelab_core.ui` |
| Which subtitle track is the main one | `homelab_core.subtitles` |

Lesson behind most of them: "I asked for it" isn't "it happened". The arrs delete and
import in the background and a Jellyfin scan can miss a change, so wait and check before
reporting success.

## Tooling
- uv for everything: `uv sync --all-packages`, `uv run --no-sync`, `uv add`. Over
  non-interactive ssh to blacklodge use `~/.local/bin/uv`. blacklodge runs Python 3.10.
- Before committing: `uvx ruff check` and `uvx ty check`. Old findings exist in
  media-concierge and stream-resolver (SPEC.md "Open"); add no new ones.
- Tests: `uv run --no-sync python -m unittest discover -s services/<svc>/tests` (and
  `libs/core/tests`). media-concierge's need its API keys set to anything on vega, and
  jellyfin-ffmpeg (blacklodge only) for test_join. To run them there before shipping: copy
  `src`, `tests`, `fonts` and the two env files to a temp dir and set `PYTHONPATH`; the
  copy gets its own `state/`.
- A change under `libs/`, `uv.lock` or the root `pyproject.toml` restarts every service on
  every host. tv-launcher then reopens our app if the TV is on outside it.

## Hosts
- **blacklodge** — the server: Ubuntu 22.04, weak 4-core AMD APU, 7 GB RAM, one 109 GB
  disk. Jellyfin (systemd), all containers, media-concierge, rain-notifier, tv-launcher,
  stream-resolver, media-transcoder submit + notify. Passwordless `sudo -n`.
- **vega** — dev machine and GPU: media-transcoder worker, stream-resolver peer, and
  `/srv/media`, which blacklodge mounts at `/media/vega`. Everything must keep working
  with vega off.
- Central time (systemd OnCalendar is local). `deploy/hosts/hosts.local.yml` says what
  runs where.
- Containers run from `~/services/<stack>` on blacklodge, NOT from this repo: `stacks/` is
  the captured config. Don't run host-up's stack part there (it clashes by
  `container_name`); after changing a stack here, apply it to the live copy by hand.

## Mechanics
- **Units are host-agnostic templates** (`%%DEPLOY_USER%%` / `%%REPO%%` / `%%UV%%`);
  `deploy/install.sh <svc> [<cmd>...]` fills them in. Edit the template and re-run it (ship
  does), not the installed `/etc/systemd/system/*` copies. All services share one venv.
- **Secrets:** shared creds in `secrets/shared.env` (found through `HOMELAB_SHARED_ENV`);
  per-service keys in `services/<svc>/.env`; stack creds in `stacks/<app>/.env`. HA home
  coordinates come from a sudo-read of the live Home Assistant config.
- **Git remote** is HTTPS via gh's credential helper.
- To try the bot without Discord: `media-concierge-dm "<message>"` on blacklodge runs one
  real agent turn (it spends API credit and can really delete things).

Open follow-ups are in SPEC.md "Open / to decide later".
