# media-concierge — SPEC

(Formerly `mediabot`; renamed 2026-10-26.)

A Discord-driven agent that manages the Jellyfin media library on the host
with minimal user input.

## Goal

The owner tells it in plain language what to watch and how they want it
(quality / audio language / subtitle language / burned or soft), and it does the
whole pipeline: find → download → identify → rename into Jellyfin layout → attach
subtitles → rescan → check → report. Plus: report what's in the library, and reclaim disk.

## Non-goals

- No web UI. Discord only.
- Not reimplementing torrent management — the existing *arr stack is the engine.
- No local LLM. Uses the Anthropic API (`MEDIA_CONCIERGE_MODEL`; live: `claude-sonnet-5`,
  default in the code: `claude-opus-5`).

## Host facts (2026-12-29)

- Ubuntu 22.04, 4 vCPU, 7 GB RAM, AMD Richland APU — **no usable HW video encoder**.
- One 109 GB disk, shared by the system, `/media/{JellyFin-Movies,JellyFin-Shows}` and
  `/media/downloads`. A second library on vega (920 GB) is mounted at `/media/vega`, on
  demand: it can be off. See "Two servers".
- ffmpeg/ffprobe: `/usr/lib/jellyfin-ffmpeg/{ffmpeg,ffprobe}` (full build, subtitle filters OK).
- Docker services: prowlarr :9696, radarr :7878, sonarr :8989, qbittorrent :8080,
  jellyseerr :5055, jellyfin-mcp :8098 (read-only). Jellyfin (systemd) :8096.
- Prowlarr → Radarr+Sonarr fullSync. qBittorrent categories `radarr`, `sonarr`, `manual`.
- the deploy user has passwordless sudo and docker group.

## Architecture

Framework: **`anthropic` Python SDK + Tool Runner** (`client.beta.messages.tool_runner`,
`@beta_tool` decorators). Not the Claude Agent SDK — that needs Node + the Claude Code
CLI, absent on this host. Tool Runner is pure Python, drives the agent loop, and we
own the tool set. `pause_turn` is not expected (no server tools) but the loop mirrors
history and can restart if it ever appears.

```
Discord ──► bot.py ──────────► agent.py (Tool Runner) ──► tools.py (@beta_tool)
            owner gate,         system prompt, turn caps        │ glue only
            history, poller                                     ▼
                │        intake.py    files enter the library ◄─┤
                └──────► organize.py  what is it, where does it go (join.py: parts)
      (every 45 s)       subs.py      find, style, sync, burn subtitles
                         removal.py   titles leave the library ◄── housekeeping.py (timer)
                         clients/*    Radarr, Sonarr, Prowlarr, qBittorrent, Jellyfin
                         titles.py, trash.py, jobs.py, disk.py, homelab_core.state
```

- **Sessions**: `bot.py` keeps a `list[MessageParam]` per Discord channel id (the
  runner keeps its own copy internally; we mirror it for continuity across messages).
  Trimmed to last ~40 turns; dropped after 30 min idle.
- **Long jobs** (downloads, imports, burns): fire-and-track. The tool returns at once with
  a job id; the poller (`intake.tick`) works the job and posts the outcome to the channel
  it came from. Jobs table in `state/jobs.json` (gitignored).
- **Permissions**: none per tool (owner-only bot, server is disposable); every mutating call
  is appended to `state/logs/actions.jsonl`. The system prompt carries the grab gate.
  `rm` is never used: deletes go through Radarr/Sonarr (permanent, they have no recycle
  bin) or the trash.
- **State files**: all through `homelab_core.state.JsonFile`.

## Adding titles (2026-12-29)
`intake.py` is the only code that finishes a new file, however it arrived: styled subtitles
for each video, ONE Jellyfin scan for all of them, and a check that Jellyfin lists them
(second scan if not, and it says so if that fails too). Four ways in:

| Way in | Who files it | How intake knows it's ready |
|---|---|---|
| `grab` (Radarr/Sonarr release) | the arr | infohash gone from the arr's queue, and its history lists the imported files |
| `add_magnet`, `grab_indexer_result` | `organize.import_download` | the torrent (by job tag / infohash) is at 100% |
| `import_file` (already on disk) | same function | at once: opens an "import" job |
| imports nobody asked us for (Jellyseerr, the arrs' UI) | the arr | `heal`, every 5 min: files under 6 h old without our styled track |

- **Downloads are matched by infohash, never by title.** `grab` only knows the release's
  guid; the arr's history maps it to the infohash. The old way looked for the title in the
  torrent's name, which fails on dots and colons, and took "not found" as "finished": Miami
  Mega Jail was announced as imported 42 s after the grab, 30 min early (2026-12-24), and
  its subtitle choice was dropped. 5 of 23 grabs had this.
- A job stores its library files as soon as they exist, so a restart resumes at the
  subtitle step instead of importing twice.
- `heal` skips files that belong to a job, so asking for Spanish or burned-in subs isn't
  overruled with English ones.
- A grab the arr drops without importing is reported after 30 min; one that never starts,
  after 2 h. One that is stuck in its queue is `StuckImports`' to report.
- media-transcoder may turn the .mkv into an .mp4 at any time: `current_path` follows it.
- Tests: `tests/test_intake.py`. Checked live with a two-episode pack.

## Imports, trash and disk housekeeping (2026-12-12)

In the Mood for Love downloaded but Radarr held it for hours at `importPending: Not
enough free space` (4.2 GB free, 4.6 GB file) and nothing reported it: `_poll_once`
(then the job poller) just kept the job open while the title sat in the arr queue. The import itself would
have cost ~0 bytes (downloads + library are one filesystem, the arrs hardlink), but
the arrs' free-space check counts the full size. `housekeeping.py`:

- `ensure_import_settings` — an arr that hardlinks into a root folder on the same
  filesystem as `MEDIA_CONCIERGE_DOWNLOADS_DIR` gets `skipFreeSpaceCheckWhenImporting`
  turned on (PUT /config/mediamanagement). Runs at bot start and every housekeeping
  pass, so a reset arr is fixed again.
- `StuckImports` — in the bot poller, checks both arr queues every
  `MEDIA_CONCIERGE_STUCK_CHECK_MIN` (5) min; a completed download in
  importPending/importBlocked/importFailed/failedPending (or completed with a
  warning/error) for `MEDIA_CONCIERGE_STUCK_GRACE_MIN` (10) min gets ONE owner DM with
  the arr's reason and free GB; again only if the reason changes or it recurs after
  clearing. State: `state/stuck_imports.json`; a failed DM is retried next check.
- `media-concierge-trash.timer` runs `python -m media_concierge.housekeeping` **every
  6 h** (00/06/12/18 + up to 5 min jitter; was weekly Sun 04:00, owner's call): re-apply
  the arr settings, bring every video to the current subtitle layout, delete watched movies
  past their grace period, empty the trash (trashed files are recoverable for at most ~6 h),
  POST `RefreshMonitoredDownloads` to both arrs, and below `MEDIA_CONCIERGE_MIN_FREE_GB`
  DM the owner with free space and the biggest `/media/downloads` leftovers no torrent
  owns (untouched for a day). Leftovers are only listed, never deleted: some are
  manual imports still waiting, or parts kept after a join.
- Torrents of arr grabs need no pruning: both arrs have `removeCompletedDownloads` on
  and qBittorrent stops at ratio 0, so the arr deletes the torrent + data once imported.
- blacklodge journald is capped at 10 MB (`/etc/systemd/journald.conf.d/size.conf`,
  host config, not in this repo).

## qBittorrent VPN heal (2026-12-12)

qBittorrent runs inside gluetun's network namespace (see stacks/README.md). When gluetun
rebuilds its tunnel, qBittorrent never recovers by itself: in testing, DHT sat at 0 for 7+
minutes. `vpn_heal.VpnHeal` runs in the bot poller and checks every 60 s. If gluetun has
logged "Public IP address is" since qBittorrent's `StartedAt`, it runs `docker restart
qbittorrent`, at most once per 5 min. Logs to the journal (`vpn-heal:`); no DM. Verified
live: a tunnel drop was healed with no manual step.

## Two servers (2026-12-29, with the owner)
`storage.py` decides where a title is filed. This host is preferred; the second server
(`MEDIA_CONCIERGE_SECOND_*`, an NFS mount; root SPEC.md) is used when a title would push
this host under `MEDIA_CONCIERGE_MIN_FREE_GB`, or when the owner names it (`server` on
`grab`, `grab_indexer_result`, `add_magnet`, `import_file`). Unset, everything stays here.
- `grab` picks the server from the release size and repoints the Radarr/Sonarr entry
  before grabbing. Everything else picks it when the file is filed.
- What running downloads still have to write counts as used, or three grabs in a row would
  each "fit".
- A title that has files, or a download on the way, stays on its server: episodes follow
  their show even if he names the other one. A movie on either counts as already there.
- Downloads always land on this host first and must fit with 2 GB to spare (system disk).
  Torrents are removed once imported, so filing on the second server does free this one.
- Copies to the other disk use a `.partial` name, and the originals go only when the whole
  import is through: a season pack cut short by a restart is picked up again whole. At
  ~47 MB/s that takes minutes, so `import_file` leaves the filing to the poller too.
- **Second server off:** a check takes at most 12 s (`storage.usage`), never a hang. An
  import that needs it waits: the job says so once and goes on when it is back. A grab for
  it is refused, and so is removing a title on it (the arr would drop its entry, and the
  files would return to Jellyfin with the server).
- Reclaiming space only considers titles on the disk being freed. Watched-movie cleanup
  only touches this host. Favorites are never picked by either.
- Tests: `tests/test_storage.py`, `WaitingTest` in `tests/test_intake.py`.

## Watched-movie cleanup (2026-12-12)
`watched_cleanup.py`, run by the 6-hourly housekeeping pass (`media-concierge-trash.timer`)
before the trash is emptied. A movie on this host that the admin user has Played, not favorited, with no
resume position and not in any Jellyfin session's NowPlaying, is deleted once it has
looked that way for `MEDIA_CONCIERGE_WATCHED_GRACE_DAYS` (3). The clock is ours
(`state/watched_cleanup.json`, `first_seen` per item id): the TV client writes UserData
directly and never sets LastPlayedDate, and it marks Played at 90% while still playing
without reporting a session. A rewatch on it only shows as a resume position, which
drops the movie from the candidates and restarts its clock. Unmark or favorite to keep.
Shows are not touched. No DMs (owner's choice); lines go to the timer's journal. The
deleting itself is `removal.py`, below.

## Removing titles (2026-12-28)
`removal.py` is the only code that takes titles out of the library. Housekeeping calls
`removal.run()` (default: watched movies past their grace period), the bot's `remove` tool
calls `removal.run(title, kind)`, and `reclaim_space` hands its plan to `Remover.remove`.
- Titles an arr manages (arr folder == the title's folder) are deleted through it with the
  entry (no import exclusion; the arrs have no recycle bin, so this is permanent). Others
  are trashed: a show's folder; a movie's own folder, or file + same-stem sidecars if loose
  in the root. Nothing outside the movies/shows roots is trashed.
- The arrs answer before they delete, so it waits for the folder to go before scanning. A
  scan in the same second kept a removed show in Jellyfin for 9 h (2026-12-27).
- After the scan it checks that Jellyfin dropped the title, and scans once more if not.
- Jellyfin takes an empty library folder for an unavailable one and keeps its titles, so
  removing the last one leaves a `.keep` file there.
- Then it rebuilds the library's home-screen card, which Jellyfin draws from one title's
  artwork and never redraws. Hand-picked cards are left alone.
By hand: `uv run --no-sync python -m media_concierge.removal [--dry-run] [TITLE --kind movie|show]`.

## External APIs / auth

| Service      | Auth                                   | Source |
|--------------|----------------------------------------|--------|
| Anthropic    | `ANTHROPIC_API_KEY`                    | `secrets/shared.env` |
| Discord      | `DISCORD_BOT_TOKEN`                    | `secrets/shared.env` |
| Radarr/Sonarr/Prowlarr | `X-Api-Key`                  | extracted from each `config.xml` → `.arr-keys.env` |
| qBittorrent  | `admin` + generated password           | media-concierge sets it, updates arr clients |
| Jellyfin     | `X-Emby-Token` API key                 | **owner provides** (Dashboard → API Keys) |
| TMDB/TVDB    | none — via Radarr/Sonarr `/…/lookup`   | proxied |
| Subtitles    | subliminal; OpenSubtitles key optional | `.env` `OPENSUBTITLES_*` if provided |

Shared creds live in the host-level `~/homelab/secrets/shared.env`, this service's keys and
settings in its own `.env`: `.env.example` lists them. Both are gitignored.

## Defaults (the "minimal input" contract)

If the owner doesn't specify, assume:
- quality **1080p** (Radarr/Sonarr profile `HD-1080p`)
- audio **English**
- subtitles **English**, **soft**, not burned: styled `.ass` sidecar + a default `.srt` copy of it
  (see "Subtitle layout")
- after a download that pushes free space < `MEDIA_CONCIERGE_MIN_FREE_GB`, the agent first proposes
  a reclaim (watched → oldest-added) and asks once; on repeat low-space it just does it.

Burn-in only when the owner says "burn"/"hardcode"/"baked in". Warn it's slow
(no HW encoder): ~0.3–1× realtime.

## Download confirmation gate (hard rule)

`grab` (the tool that actually sends a torrent to qBittorrent) is **never** called
without the owner confirming the specific release first. The flow is always:

1. `find` → resolve the title (TMDB/TVDB id, year, overview).
2. `search_releases` → Prowlarr search; return ranked candidates each with:
   release **name**, **size**, **seeders/leechers**, parsed **resolution**, parsed
   **video codec**, parsed **audio** language(s)/codec, parsed **subtitle** hints,
   **indexer**, release group.
3. Bot posts the top candidate (+ 2–3 alternatives) and **waits**. It states exactly
   what will be grabbed: "`<release name>` · 1080p x265 · ENG audio · 12.3 GB · 340
   seeders · from EZTV — grab this?"
4. Only on an explicit yes / "grab #2" / etc. does the agent call `grab(release_guid)`.
5. `grab` registers a job; the poller reports once it is imported, subtitled and in Jellyfin.

The system prompt makes this non-negotiable and forbids `grab` before a confirm in
the same conversation. `get` is a convenience that runs steps 1–3 only.

`add_magnet` is **exempt** from this gate: the owner handing over a magnet link (or
`.torrent` URL) is itself the confirmation of exactly what to download. See
"Manual magnet import" below.

## Manual magnet import

The indexer search (step 2 above) only surfaces releases Radarr/Sonarr can parse and
match to an exact title+year(+season/episode) under the requested quality profile.
Well-seeded releases with nonstandard names, year mismatches, season-pack labels, or
off-profile quality are dropped by the arr before the owner sees them — even though
Prowlarr's indexers return them. When the owner finds such a release
himself, `add_magnet` bypasses the arrs entirely:

1. The magnet (or `.torrent` URL) is added to qBittorrent under category `manual`
   (save path `MEDIA_CONCIERGE_DOWNLOADS_DIR`), tagged `mb-<rand>` so the poller can track it by
   tag (robust against name/metadata resolution lag); infohash is a fallback match.
2. A `magnet` job is registered (`media_kind`, `title_hint`, subs prefs in detail).
3. On completion `intake` files it with `organize.import_download()`: every episode of a
   season pack as `Title - SxxExx.ext`, a movie as `Title (Year)` (see "Movies in several
   files"), identified via guessit + arr lookup from the torrent name. Then the torrent is
   dropped from qBittorrent (files were moved, not copied — avoids the dangling-seed
   `file_open` errors) and it finishes like any other (see "Adding titles").

`import_file` uses the same function for something already on disk. Subtitles beside a video
come along when they are named after it, or when a movie has the folder to itself. If no
file can be placed, nothing moves and it's an error; `title_hint` "Show S01E02" names the
episode of a single file.

**Which film:** a movie is never filed under "the first lookup hit" (that is how Anno's
Ritual (2000) became The Ritual (2025), subs included). The title has to match and be the
only fit; the year comes from the hint, else from the release name, and may be one off.
Otherwise the tool returns the candidates with TMDB ids and the owner is asked, before the
download when `kind` is "movie", else at import (files stay put). `title_hint` accepts
`Title (Year) tmdb:ID`, which settles it outright. Shows still take Sonarr's first hit.

**Movies in several files (2026-12-27):** R.O.D - Read or Die is one film on TMDB but was
released as OVA 1-3; the import filed the biggest file (part 3) as the film and said
nothing about the others. `join.py` now compares files of similar size (>= half the
biggest) with the film's runtime from Radarr: the biggest is the film if only it is about
that long; files numbered 1..n that add up to it are joined (stream copy, plus the text
subs all parts have) and the originals kept; anything else raises, nothing moves, and the
owner is asked. Every import lists the videos it left behind. One joined file rather than
Jellyfin `-partN` names because the TV page plays only part 1 and marks the whole movie
watched after it, which starts the watched-cleanup clock. Movies grabbed through Radarr
(`grab`) are imported by Radarr itself and don't go through this.

Note: magnet imports are **not** tracked by Radarr/Sonarr (they never grabbed them),
so they appear in Jellyfin but not in the arr library views.

## qBittorrent status monitor

`qbmonitor.tick()` runs inside the bot poller every cycle (after `intake.tick`) and watches EVERY torrent in
qBittorrent, however it was added — bot grab/magnet, Radarr/Sonarr, or the qBit
UI. It DMs the owner on four edges, keyed by infohash in `state/qbmon.json`
(so each fires once and survives restarts; the first run after a fresh state file
records existing torrents silently — no `added` burst):

- **added** — a new infohash appears.
- **progress** — a summary of active downloads every `MEDIA_CONCIERGE_QBMON_SUMMARY_MIN` min
  (default 5). A download gaining < `MEDIA_CONCIERGE_QBMON_FAST_PCT` (1%) in a window is a
  trickle: it's held out of the summary until it accumulates `MEDIA_CONCIERGE_QBMON_SLOW_STEP_PCT`
  (5%) since last shown, so a near-dead torrent alerts per 5% rather than every
  5 min at ~0%.
- **stalled** — no progress for `MEDIA_CONCIERGE_QBMON_STALL_MIN` min (default 10); warns once
  per stall episode, re-arms when it resumes.
- **completed** — reaches 100%; suppressed when a bot job tracks it, by infohash
  (that job posts the result of the import instead).

## Tools
The tools are the `@beta_tool` functions in `tools.py`; their docstrings are what the model
reads, so they are the reference. In short:
- **Look:** `library_report`, `queue_status`, `disk_report`, `find`, `search_releases`,
  `search_indexers`, `get` (find + search, never grabs), `job_status`, `cost_status`.
- **Add:** `grab` and `grab_indexer_result` (only after the owner confirms the release),
  `add_magnet`, `import_file` (shows what it identified first), `attach_subs`,
  `jellyfin_scan`.
- **Remove:** `remove`, `reclaim_space` (plan first), `empty_trash`.
- **Other:** `set_credit`, `run_shell` (arbitrary, as the deploy user, logged with its
  reason; covers the long tail).

## Testing

- Unit tests: `uv run --no-sync python -m unittest discover -s services/media-concierge/tests`
  (needs the API key variables set, to anything; test_join needs jellyfin-ffmpeg).
- `scripts/smoke.sh`: read-only calls against the real services. Each client also runs alone
  (`python -m media_concierge.clients.arr`).
- `media-concierge-dm "<message>"`: one real agent turn on the live bot without Discord.

## Open questions / risks

- 7 GB RAM: agent + discord.py is light (~150 MB); risk is ffmpeg burn + Jellyfin
  transcode concurrently. Burn jobs run `nice -19` and one-at-a-time.
- Subtitle provider reliability without OpenSubtitles key — subliminal falls back to
  Podnapisi/TVsubtitles/Gestdown; quality varies. Ask owner for a free OS key.
- Indexers go down (1337x was removed 2026-12-12); keep 2–3 so search degrades gracefully.

## Run & usage
Deployed with `deploy/install.sh media-concierge` (first time) or `deploy/ship.sh`; logs:
`journalctl -u media-concierge -f`, housekeeping: `-u media-concierge-trash`. On a new host,
fill `.env` from `.env.example`, then once:
- `scripts/setup_infra.py` — indexers, arr renaming, qbit categories, `.arr-keys.env`
- `scripts/setup_flare_indexers.py` — FlareSolverr proxy + EZTV

### Usage (Discord)
DM the bot, or @mention it in a channel. Only `OWNER_DISCORD_ID` is obeyed.
- "what's in the library" / "what's downloading" / "how much space is left"
- "get me Dune Part Two in 1080p" → it shows release candidates and waits for you
  to pick one before it downloads
- "grab #2" / "yes" → downloads, imports, adds subs, reports when it's in Jellyfin
- "burn spanish subs into <file>" → slow background re-encode
- "clean up /media/downloads/<thing>" → identifies + files into the library
- "remove <title>" → deletes it everywhere and confirms once Jellyfin has dropped it
- "free up 20 GB" → shows a plan (watched → oldest); "do it" to execute

### Services touched
qBittorrent auth: subnet-whitelisted (`172.16.0.0/12` + localhost) so host + arr
bypass login. FlareSolverr at :8191 for Cloudflare-gated indexers. Radarr/Sonarr
renaming is ON so imports land as `Title (Year)/…`.

## Subtitles vs media-transcoder (2026-10-27)
The two used to fight: soft subs were muxed into the video, which needs an mkv, so
attaching subs to a transcoder-made mp4 remuxed it back to mkv (not direct-playable
on the TV), and the transcoder never retried. Now mp4 is the final format and
subtitles always live beside the video:
- soft subs = `<stem>.<lang>.styled.ass` (house style) + `<stem>.<lang>.default.srt`;
  the video is never rewritten. See "Subtitle layout".
- With several tracks in the language, the primary one (most dialogue; never forced
  / signs & songs; plain over SDH on a tie) is used: `homelab_core.subtitles`,
  shared with media-transcoder. Cue counts come from the mkv statistics tag when
  present, else one ffmpeg pass over all candidates.
- Only this video's own sidecars are candidates (other subs in the folder only when
  the video is alone there), so season folders don't cross-wire episodes.
- Online-fetch intermediates (`.srt`, `.synced.srt`) are deleted once styled.

## Search: arr-matched first, free-text safety net (2026-10-28)
`search_releases` asks Radarr/Sonarr, which only return releases their parser ties
to the exact title they searched. Whenever that has nothing live at the wanted
resolution it appends `indexer_search` results: Prowlarr free text over every
indexer with the title, title + year, original + alternate titles (only from a
lookup hit whose names contain the query), and `S01` / `Season N` for shows;
releases must name the title (other-year namesakes and wrong seasons dropped);
ranked live > real season packs (shows) > wanted resolution > seeders; 0-seeder
releases are shown as DEAD so the bot says "exists but dead", not "not found".
Results carry short ids (`i3`); `grab_indexer_result` (grab gate applies) resolves
a Prowlarr link to a magnet or .torrent (falling back to the info-hash) and runs
the same download -> import -> subs path as `add_magnet`. `search_indexers` runs
the free-text search alone. Tests: `tests/test_indexer_search.py`.


## Subtitle layout (2026-12-19)

Problem: the styled `.ass` used to be the default track (`.en.default.ass`). Jellyfin
for Android TV / Fire TV (0.20) only takes ASS as a real track with its "Direct play
ASS subtitles" (libass) setting on, which is off by default; otherwise its device
profile asks for ASS burn-in, i.e. a video transcode, and video transcoding is off for
this server's user, so the movie fails to start (Better Luck Tomorrow, whose only
track was our `.eng.ass`). Movies that also had an `.srt` played, but with the plain
SRT, so no house style.

Layout now, per video and language:
- `<stem>.<lang>.default.srt`: DEFAULT. The house style as SRT: ffmpeg's ASS->SRT
  gives `<font color="#ffff00"><i>..</i></font>`; `face`/`size` are dropped (no client
  has the font; `size="54"` is the ASS pixel size, which HTML-style renderers read as
  the biggest font). Every client direct-plays SRT; ExoPlayer renders the colour and
  italic. Outline, font and size come from the client's own subtitle settings.
- `<stem>.<lang>.styled.ass`: the full style, not default. Picked by hand on clients
  with libass, by jellyfin-web, and first by our TV page (which draws ASS itself).
- release / online source subs stay as they are, as plain fallbacks (online: the
  `.synced` re-timed copy is kept, the raw download dropped).

`subs.ensure_compat` migrates a video (legacy `.default.ass` or transcoder-named
`.eng.ass` with our style -> `.styled.ass`, writes / refreshes the SRT when it's older
than the .ass); the 6 h housekeeping pass runs it on the whole library and then
refreshes the changed items one by one (`Jellyfin.refresh_streams`, Default mode, no
metadata/images), so the external tracks don't drop out. First run: 33 videos;
backup of every sidecar before it: blacklodge `~/backups/subs-sidecars-2026-12-19.tgz`.
Verified by replaying the Android TV 0.20.2 device profile in PlaybackInfo (libass
off): Better Luck Tomorrow goes from a transcode URL with ASS `Encode` to direct play
with the SRT as the default track.
