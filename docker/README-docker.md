# Gamdl in Docker — daily playlist ripping + library consolidation

Containerized [gamdl](../README.md) 5.x, built **from this repository's
source**. Two workflows are supported:

1. **Daily playlist runs** — a fresh `docker compose run --rm` container rips
   the mounted `playlists/playlists.txt` list on a schedule, then exits. The
   default command already routes tracks into the `Lossless` / `Lossy` /
   `Atmos` library subdirs (`--codec-dirs`) and generates M3U8 playlists
   (`--save-playlist`). See [Daily operation](#daily-operation) and
   [M3U playlists](#m3u-playlists).
2. **Library consolidation** — the same image can do the per-library split
   and the Atmos-only re-pull as separate runs. See
   [Multi-library](#multi-library-consolidation) and [Atmos pulls](#atmos-pulls).

All state is persisted in a mounted volume, so the SQLite dedupe indexes
survive between runs. Nothing runs permanently: every invocation is
one-shot — the container comes up once (e.g. daily via cron/systemd), rips,
and goes back down.

## Layout

```
docker/
├── Dockerfile               # multi-stage build: rust/maturin builder -> slim runtime
├── Dockerfile.dockerignore  # build-context allowlist (excludes .git, native/target, root clutter)
├── docker-compose.yml       # volumes + default daily command + override examples
├── .env.example             # copy to .env and adjust (this host: uid/gid 1002)
├── gamdl-daily.sh           # wrapper: logging, empty-list guard, lock retry, notify hook
├── seed-auth.sh             # COPY host ~/.gamdl/apple-auth.json into the config volume
├── playlists/
│   └── playlists.txt        # the rip list (edit this; # comments supported)
├── config/                  # (gitignored) persistent gamdl state -> container /config
│   └── .gamdl/              #   apple-auth.json, config.yml, media.sqlite3, ...
└── logs/                    # (gitignored) daily run logs
```

## Build

```sh
cd docker
docker compose build
# or explicitly:
docker build -f docker/Dockerfile -t gamdl-local:latest \
  --build-arg UID=$(id -u) --build-arg GID=$(id -g) ..
```

The image builds gamdl **from this repository's source** (`pyproject.toml` +
`uv.lock`, console script `gamdl` = `gamdl.cli.main:main`), including the
native `gamdl._native` Rust extension (maturin/pyo3 + cmake; the vendored
apple-auth C SDK builds mbedTLS/JSON/plist via CMake `FetchContent`, which
**downloads them from GitHub at build time** — the build needs network access
to crates.io, PyPI and github.com). Base image is `python:3.13-slim`
(`requires-python >= 3.10`; the host venv uses 3.14 via `.python-version` —
3.13 is within the supported range and the pyo3 extension is abi3-py310).
Installed with the **`widevine` extra** (`pywidevine`). Runtime is
`python:3.13-slim` + the standalone venv — no uv/rust/cmake in the final
image. Smoke test:

```sh
docker compose run --rm gamdl --version
docker compose run --rm gamdl --help
```

### DRM / Widevine

No external CDM file is needed: gamdl bundles a default Widevine **L3**
device (`src/gamdl/drm/default_wvd.py`, generic Android SDK device). For a
provisioned device instead, set `auth.widevine_device_path` in
`config/.gamdl/config.yml` or pass `--widevine-device-path`. ALAC/kotone
support is vendored in-repo (`vendor/kotone` → staged into the wheel), so
ALAC/lossless pulls work without extra setup.

## First-run authentication

gamdl needs an authenticated Apple Account (`apple-auth.json`; default path
`~/.gamdl/apple-auth.json`, resolved by
`src/gamdl/api/apple_music/app/state.py:account_path`). Two options:

1. **Copy the host auth state (recommended for this setup):**

   ```sh
   ./seed-auth.sh            # copies ~/.gamdl/apple-auth.json -> config/.gamdl/
   ```

   The host file is only **copied**, never moved or deleted. The destination
   honors `GAMDL_CONFIG_DIR` from `.env`. If the host re-authenticates or the
   session rotates, re-run `./seed-auth.sh`.

2. **Interactive sign-in inside the container:**

   ```sh
   docker compose run --rm gamdl auth
   ```

   Requires a TTY (`compose run` provides one). Writes
   `config/.gamdl/apple-auth.json` directly.

### Single-process rule (device lock)

gamdl holds `~/.gamdl/apple-auth.json.lock` (a `filelock.FileLock` with
**`timeout=0`** — see `state.py:AccountState.locked`) for the duration of an
authenticated run and fails fast with
`Another process is using this Apple Account device.` if it is held.

- **One authenticated gamdl process at a time.** Do NOT mount the live host
  `~/.gamdl` into the container: the host-side watcher grabs the lock briefly
  every 10–30 min and container runs would fail instantly, and concurrent
  writes to auth state/SQLite are best avoided.
- The container therefore keeps **its own state volume** (`GAMDL_CONFIG_DIR`)
  with its own lock file. It cannot disturb host runs; host probes cannot
  disturb it.
- Running a second container process while one is active (e.g. a manual
  `compose run` overlapping the daily run) hits the container's own lock —
  `gamdl-daily.sh` retries that case (3×, 90 s apart).
- Sharing one session between host and container is fine, but avoid long
  simultaneous runs.

## Configuration (`.env`)

Copy `.env.example` to `.env` and adjust:

| Variable | Default | Meaning |
| --- | --- | --- |
| `GAMDL_CONFIG_DIR` | `./config` | Persistent state volume (auth, config.yml, **media.sqlite3 indexes**) |
| `GAMDL_PLAYLISTS_DIR` | `./playlists` | Directory containing `playlists.txt` (mounted read-only) |
| `GAMDL_OUTPUT_DIR` | `/mnt/e/gamdl` | Music root (MUSIC_ROOT) mounted at `/music` |
| `GAMDL_UID` / `GAMDL_GID` | `1002`/`1002` on this host | Host user ids so bind mounts are writable |

**Windows drives → WSL paths** (this host):

| Windows | WSL (host) | Inside container |
| --- | --- | --- |
| `E:\gamdl` (current library) | `/mnt/e/gamdl` | `/music` |
| `Z:\Media\Music` (target) | `/mnt/z/Media/Music` | `/music/...` subdirs |

`Z:` is a Windows SMB share. It appears inside WSL at `/mnt/z` when mounted
and can be bind-mounted into containers like any host path. If `/mnt/z` is
empty/missing, mount the share on the Windows/WSL side first; until then keep
`GAMDL_OUTPUT_DIR=/mnt/e/gamdl` and merge into `Z:` host-side afterwards.

Inside the container `HOME=/config`, so all gamdl defaults
(`~/.gamdl/config.yml`, `~/.gamdl/media.sqlite3`, `~/.gamdl/apple-auth.json`)
land in the mounted volume automatically — no path overrides needed. On first
run gamdl creates a default `config/.gamdl/config.yml` (chmod 600). Note:
bind mounts (not named Docker volumes) are used deliberately so
`seed-auth.sh` can populate the state from the host and so the SQLite files
stay inspectable.

## The playlist list

Edit `playlists/playlists.txt` — one input per line, `#` comments and blank
lines ignored (same parsing as `gamdl rip` file inputs,
`src/gamdl/cli/commands/input_urls.py`):

- Catalog playlist: `https://music.apple.com/us/playlist/<slug>/pl.<32-hex>`
- **Your** library playlist: `https://music.apple.com/us/library/playlist/<slug>/pl.u-<id>`
- Album / song / music-video / uploaded-video URLs
- `isrc:USUM71703085`

Playlist URLs are expanded to their tracks automatically — playlist tracks
auto-select without a terminal (`PLAYLIST_TRACKS` ∈ `DEFAULT_AUTO_SELECT`),
which is what makes unattended runs possible.

## Daily operation

```sh
docker compose run --rm gamdl            # rip playlists.txt (default command)
./gamdl-daily.sh                         # same, with logging + retry + notify
```

The default container command is:

```
gamdl rip /playlists/playlists.txt --no-progress --output-dir /music \
      --save-metadata --codec-dirs --save-playlist \
      --unavailable-log /config/unavailable-links.log
```

- `--no-progress` keeps logs plain (no dynamic TUI);
- `--save-metadata` stores resolved tags in SQLite;
- `--codec-dirs` routes each track into the `Lossless` / `Lossy` / `Atmos`
  subdir of `/music` matching the codec actually delivered (see
  [Multi-library](#multi-library-consolidation));
- `--save-playlist` writes an M3U8 per playlist (see
  [M3U playlists](#m3u-playlists));
- unavailable-stream links are appended to `config/unavailable-links.log`
  for later review.

### Changing the command (parameterization)

The default command is a plain list in `docker-compose.yml`. Both new flags
are boolean pairs (`--codec-dirs/--no-codec-dirs`,
`--save-playlist/--no-save-playlist`), so any variation is a **full command
replacement** — anything you pass to `compose run` or `gamdl-daily.sh`
*replaces* the default command (it is not merged into it):

```sh
# Ad-hoc: one playlist, no codec dirs, no M3U, plain logging
docker compose run --rm gamdl rip \
  https://music.apple.com/us/library/playlist/my-mix/pl.u-XXXXXXX \
  --output-dir /music --no-codec-dirs --no-save-playlist --no-progress

# Scheduled runs with a different command:
./gamdl-daily.sh rip /playlists/playlists.txt --output-dir /music --no-progress
```

To change the standing default itself (e.g. drop `--save-playlist` for all
daily runs), edit the `command:` list in `docker-compose.yml`.

If you prefer the library-wide variant instead of playlists (more dupes —
that was the original concern), this also works non-interactively:

```sh
docker compose run --rm gamdl library --library-auto-select all --no-progress
```

(`library` requires a terminal only when browsing/`--select`; with
`--library-auto-select` it is unattended.)

## M3U playlists

`--save-playlist` (in the default command) generates one `.m3u8` per
playlist input. Where they land (defaults from `PathFormatter`,
`src/gamdl/download/paths.py`):

```
/music/Playlists/<playlist-artist>/<playlist-title>.m3u8
```

- Folder template `Playlists/{playlist_artist}` and file template
  `{playlist_title}` come from `--playlist-folder-template` /
  `--playlist-file-template` (config keys `output.playlist_folder_template`,
  `output.playlist_file_template`; YAML defaults `save_playlist: false` —
  the container command opts in explicitly).
- Only tracks that came from a playlist input get an M3U entry: the runner
  passes `save_playlist` per track only when the media has a playlist source
  (`src/gamdl/cli/commands/runner.py`), so plain album/song/ISRC lines in
  `playlists.txt` download normally without touching any M3U file.
- The audio itself still follows the album layout (`/music/Lossless/...`
  etc. with `--codec-dirs`); the `Playlists/` tree holds only the M3U8
  files, and entries are paths relative to the M3U8's own directory
  (e.g. `../../Lossless/<Artist>/<Album>/01 Track.m4a`).
- M3U8 generation is idempotent per run: `PlaylistWriter.add` updates an
  existing file in place, keeping the playlist track order (position =
  playlist index) and not duplicating entries.

## Multi-library consolidation

Target layout: `Z:\Media\Music\Lossless\<Music>`,
`Z:\Media\Music\Lossy\<Music>`, `Z:\Media\Music\Atmos\<Music>` →
`/mnt/z/Media/Music/{Lossless,Lossy,Atmos}` on the host. Mount the music
**root** once (`GAMDL_OUTPUT_DIR=/mnt/z/Media/Music` → `/music`).

### Default: one run, `--codec-dirs`

The daily default command already passes `--codec-dirs`, so a single run
over `playlists.txt` splits the library automatically — no per-library runs
and no per-library databases:

```sh
docker compose run --rm gamdl rip /playlists/playlists.txt \
  --output-dir /music --codec-dirs --save-playlist --no-progress
```

How routing works (`src/gamdl/download/paths.py`, codec class map):

- Every **song** lands under the fixed directory of the codec class it was
  *actually delivered* in: `Atmos` (atmos), `Lossless` (alac, alac-lossless,
  alac-hires), `Lossy` (aac variants, ac3).
- The routing codec is the selected stream's codec, so tracks whose preferred
  stream is unavailable fall back to the class they actually receive. With
  the default codec priority (`aac`) everything lands in `Lossy`; pass
  `--song-codec-priority atmos,alac,aac` to prefer Atmos, then ALAC, then
  AAC.
- Missing/unrecognized codecs and **videos** (music videos, uploaded
  videos) are never routed — they keep the normal layout directly under
  `/music`.
- `--no-codec-dirs` keeps the classic layout (byte-for-byte as before).

### One database is enough

`MediaDatabase` (`src/gamdl/download/database.py`) stores root-relative
paths, and with `--codec-dirs` the codec directory is part of each relative
path (`Lossless/<Artist>/<Album>/...`). A single SQLite index
(`/config/.gamdl/media.sqlite3`, root `/music`) therefore covers all three
classes: the same track delivered as AAC and later as ALAC gets *different*
relative paths, so the UNIQUE-path collision the old per-library databases
worked around cannot happen. Keep the `--output-dir` + `--database-path`
pairing stable — an index is only meaningful together with its root.

Per-run `--database-path` is still available for **genuinely separate
roots** (e.g. a throwaway test dir):

```sh
docker compose run --rm gamdl rip <url> --output-dir /tmp/test \
  --database-path /config/.gamdl/media-test.sqlite3
```

### Explicit per-library runs (alternative)

If you prefer forcing one class per run instead of codec-priority routing,
run with `--no-codec-dirs` (codec dirs would otherwise nest a class dir
*inside* the library dir) and one database per output root:

```sh
# Lossless (ALAC; virtual "alac" picks the best available tier)
docker compose run --rm gamdl rip /playlists/playlists.txt \
  --output-dir /music/Lossless \
  --database-path /config/.gamdl/media-lossless.sqlite3 \
  --song-codec alac --no-codec-dirs --no-progress

# Lossy (default codec priority is already ["aac"])
docker compose run --rm gamdl rip /playlists/playlists.txt \
  --output-dir /music/Lossy \
  --database-path /config/.gamdl/media-lossy.sqlite3 --no-codec-dirs --no-progress
```

For per-root `organize` / `database scan` (which read `database.path` from
`config.yml` rather than a flag), use a per-root config file via the global
`--config` option (env var `GAMDL_CONFIG`):

```sh
cp config/.gamdl/config.yml config/.gamdl/config-lossless.yml
# edit config-lossless.yml: output.directory: /music/Lossless,
#   database.path: /config/.gamdl/media-lossless.sqlite3
docker compose run --rm gamdl --config /config/.gamdl/config-lossless.yml \
  organize --dry-run
```

With the codec-dirs single-root pattern no such profiles are needed:
`organize --directory /music` and `database scan --directory /music` work
against the single default DB as-is.

## Atmos pulls

`atmos` is a first-class `SongCodec` (`src/gamdl/media/song/enums.py`,
stream regex `audio-atmos-.*` in `media/song/constants.py`). To re-pull the
library keeping only Atmos-capable tracks, the codec-dirs single-root form
reuses the default output root and database — delivered Atmos tracks land
in `/music/Atmos/...` exactly where `--codec-dirs` would put them anyway:

```sh
docker compose run --rm gamdl rip /playlists/playlists.txt \
  --output-dir /music --codec-dirs \
  --song-codec atmos --no-progress \
  --unavailable-log /config/unavailable-atmos.log
```

(A dedicated-root variant — `--output-dir /music/Atmos
--database-path /config/.gamdl/media-atmos.sqlite3 --no-codec-dirs` — also
works if you want the Atmos pull fully isolated from the main index.)

What to expect (verified against `media/song/stream.py` + `cli/errors.py`):

- Tracks **with** an Atmos stream download normally.
- Tracks **without** one raise `StreamNotAvailableError` → reported as
  `Requested codec or stream unavailable` (an *expected* failure, no
  traceback), the link is appended to `--unavailable-log`, and the run
  **exits 1** if any track failed. That exit code is expected for an
  Atmos-only pull over a full library — treat the unavailable log as the
  "not Atmos" manifest.
- The SQLite codec-aware skip (`find_by_media_id(codec=...)`,
  `downloader.py`) only runs in codec-**priority** mode; exact `--song-codec`
  mode skips purely on file existence. With `--codec-dirs` the Atmos
  destination always lives under `/music/Atmos/`, which never collides with
  AAC files elsewhere in the root, so a re-pull correctly skips only tracks
  already present as Atmos. Without codec dirs, give Atmos its own
  `--output-dir` (an Atmos pull into a directory that already holds AAC
  files at the same paths would just skip them — or use `--overwrite` to
  replace in place, at your risk).
- Atmos audio is EC-3 based; no kotone needed (unlike ALAC).

## Organize, sync and index maintenance

All offline except `sync playlists` (Apple Music API for membership checks):

```sh
# Preview reorganization by embedded tags — no file/SQLite changes:
docker compose run --rm gamdl organize --dry-run --directory /music

# Actually reorganize (updates playlists + recorded SQLite paths):
docker compose run --rm gamdl organize --directory /music

# Compare local M3U playlists against Apple Music, no writes/downloads:
docker compose run --rm gamdl sync playlists --dry-run --directory /music

# Index health:
docker compose run --rm gamdl database info
docker compose run --rm gamdl database scan --dry-run --directory /music
docker compose run --rm gamdl database prune --dry-run
```

`organize` exits 1 on collisions/errors; `--playlists-only` repairs/rebases
playlist paths without moving media. For per-library runs use the
`--config` profile trick from the multi-library section (organize/database
take `--directory` but not `--database-path`).

## Scheduling (NOT installed — user approval required)

The container is not left running; a scheduler starts it once a day.

**cron** (from the host user's crontab, `crontab -e`):

```cron
30 4 * * * /home/margey/Documents/projects/gamdl/docker/gamdl-daily.sh
```

**systemd user timer** (alternative): a oneshot service
`ExecStart=/home/margey/Documents/projects/gamdl/docker/gamdl-daily.sh`
plus a `*.timer` with `OnCalendar=*-*-* 04:30:00`, `Persistent=true`.

`gamdl-daily.sh` appends to `logs/gamdl-YYYY-MM-DD.log`, skips the run when
`playlists.txt` has no active lines, retries up to 3× (90 s apart) **only**
on the device-lock contention message, and returns gamdl's exit code.
Optional failure hook: `GAMDL_NOTIFY_CMD='<shell command>' ./gamdl-daily.sh`.
Extra args replace the default command:
`./gamdl-daily.sh rip https://music.apple.com/us/playlist/.../pl.xxx --no-progress`.

## Dedupe behavior

Two layers, both persisted in the `GAMDL_CONFIG_DIR` volume:

1. **File-existence skip** — `overwrite` defaults to false, so tracks whose
   destination file already exists under the output dir are skipped without
   any media transfer.
2. **SQLite media index** — `--database` is on by default; the index lives at
   `database.path` (default `/config/.gamdl/media.sqlite3`) and tracks which
   files belong to which Apple Music media ids. In codec-priority mode the
   lookup is also codec-aware (see Atmos section).

Because the volume persists across runs (and the container is ephemeral),
re-running the same playlist skips everything already downloaded. Keep the
same output-dir + database pairing or the index won't match.

## Failure handling

- Exit code: `0` when no track failed, `1` otherwise (gamdl's own codes;
  also 1 for "no media found" and discovery/auth failures; usage errors exit
  2). An Atmos-only pull over a full library normally exits 1 (see above).
- Logs: `docker logs` is not applicable (`run --rm`); `gamdl-daily.sh`
  captures everything into `logs/gamdl-<date>.log`.
- Device-lock contention inside the container is retried by
  `gamdl-daily.sh`; never kill the host-side watcher that holds
  `~/.gamdl/apple-auth.json.lock`.
- Per-track failures are listed by gamdl at the end of the run; unexpected
  ones include short tracebacks (suppress with `--no-tracebacks`).
- Optional notify hook via `GAMDL_NOTIFY_CMD`.

## Security notes

- `config/.gamdl/apple-auth.json` is an Apple Account session — treat it like
  a password. `docker/.gitignore` excludes `config/`, `logs/` and `.env`.
- Files are created 0600/0700 where gamdl does so itself; the bind-mounted
  host directories should stay owned by your user.
- Tracebacks in logs may contain signed URLs — review before sharing.
