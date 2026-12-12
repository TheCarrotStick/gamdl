# Dockerization plan — gamdl 5.x fork

Status: docker/ build+runtime files audited and completed (2026-12-11).
This document records what exists, what was fixed in this pass, and what
REMAINS — in particular the src/ changes that multi-library DB tracking will
eventually want (deliberately NOT made here: src/ and tests/ are mid-merge
and must not be touched).

## 1. What exists (prior session) and what the audit found

All files under `docker/` were audited line-by-line against the actual repo.

### Verified correct (no change needed)

| Item | Evidence in repo |
| --- | --- |
| Entry point `gamdl` | `pyproject.toml` `[project.scripts] gamdl = "gamdl.cli.main:main"`; Dockerfile `ENTRYPOINT ["gamdl"]` |
| Python 3.13 base | `requires-python = ">=3.10"` (classifiers to 3.14); host `.python-version` is 3.14; pyo3 is `abi3-py310` (`native/Cargo.toml`) — 3.13 image is in-range |
| `widevine` extra + bundled L3 device | `pyproject.toml` `[project.optional-dependencies]`; `src/gamdl/drm/default_wvd.py` exists |
| Build inputs | `build_support/backend.py` (PEP 517 shim → maturin + `stage_vendor.py`), `native/` (cargo + apple-auth CMakeLists), `vendor/kotone`, submodules checked out (`.gitmodules`, `build_support/dependencies.json` pins) |
| Auth paths | `src/gamdl/api/apple_music/app/state.py:account_path()` → `~/.gamdl/apple-auth.json`; host has the `.json` form (no legacy dir) |
| Device lock | `state.py:AccountState.locked()` — `FileLock(path + ".lock", timeout=0)`, message `Another process is using this Apple Account device.` — matches `gamdl-daily.sh` retry grep verbatim |
| Compose default flags | `rip --output-dir/--no-progress/--save-metadata/--unavailable-log` all exist in `src/gamdl/cli/options.py` (RipOptions); `--database` defaults on via `database.path` (~/.gamdl/media.sqlite3) through `loader.py:click_default_map` |
| URL-file parsing | `src/gamdl/cli/commands/input_urls.py` — `#` comments, blank lines, `https://`/`http://`/`isrc:` — matches `playlists/playlists.txt` docs |
| Unattended playlist runs | `DEFAULT_AUTO_SELECT = {ALBUM_TRACKS, PLAYLIST_TRACKS}` (`src/gamdl/media/constants.py`); `library --library-auto-select` bypasses `require_terminal` (`cli/commands/library.py`) |
| `organize --dry-run` | `cli/commands/organize.py` (also `--playlists-only`, templates, `--truncate`; exits 1 on collisions/errors) |
| Atmos codec | `SongCodec.ATMOS = "atmos"` (`src/gamdl/media/song/enums.py`), stream regex `audio-atmos-.*` (`media/song/constants.py`) |
| `.env` not committed | `docker/.gitignore` covers `.env`, `config/`, `logs/`, `*.log` (confirmed via `git check-ignore`) |

### Fixed in this pass (docker/ only)

1. **Stale Z: guidance.** Old files claimed "Z: is SMB-only and CANNOT be
   mounted into containers". On this WSL host `/mnt/z` exists (the Z: SMB
   share mount point). `.env`, `.env.example`, `docker-compose.yml` and
   `README-docker.md` now document the drive map (E:\gamdl → /mnt/e/gamdl;
   Z:\Media\Music → /mnt/z/Media/Music) with generic `${MUSIC_ROOT}`-style
   guidance. Current `.env` value kept at `/mnt/e/gamdl` because `/mnt/z` is
   presently empty/unmounted.
2. **`seed-auth.sh`** now resolves `GAMDL_CONFIG_DIR` from `docker/.env`
   (same substitution rule compose uses) so seeding can't drift from the
   `/config` bind mount. Copy semantics unchanged (never touches host file,
   strips stale `.lock`, 0600).
3. **`docker-compose.yml`**: added commented multi-library examples
   (per-library `--output-dir` + `--database-path`), corrected codec advice
   (Lossless = `--song-codec alac` virtual codec; Lossy = default aac
   priority; Atmos = `--song-codec atmos`), documented the single-process
   rule in the header.
4. **`README-docker.md`**: rewrote with sections for multi-library
   consolidation, Atmos pulls (incl. exit-code-1 semantics and the
   exact-codec-skip caveat), `organize`/`sync playlists`/`database`
   maintenance with dry-runs, per-library `--config` profiles, corrected
   Z:/mnt/z docs, and build network requirements (crates.io, PyPI, GitHub
   — CMake `FetchContent` downloads mbedTLS 3.6.8 / nlohmann-json / libplist
   at build time).
5. **`gamdl-daily.sh`**: audited, left as-is (command/flags/retry string all
   match the real CLI).

### Deliberate design choices (not defects)

- **Bind mounts, not named volumes**, for `GAMDL_CONFIG_DIR`: `seed-auth.sh`
  must populate the state from the host, and the SQLite indexes stay
  inspectable. Persistence across runs is identical.
- **Copied auth, not live-mounted `~/.gamdl`**: the container gets its own
  `apple-auth.json.lock`, so host-side watcher probes (every 10–30 min) can't
  fail container runs with `timeout=0`. Trade-off: re-seed after host
  re-auth; avoid long simultaneous runs (one authenticated process at a
  time).
- **No in-image cron service**: `gamdl-daily.sh` + host cron/systemd timer
  keeps the container ephemeral (`run --rm`). A cron service would require
  adding a cron daemon to the image — rejected for now.

## 2. What REMAINS — src/ changes (documentation only; do NOT edit src/ here)

### 2.1 Multi-library DB tracking (the main one)

Current mechanics (verified):

- `cli/commands/runner.py` (~line 332): `MediaDatabase(Path(options.database_path), root=formatter.output_dir, ...)` — the DB root is always the run's output dir.
- `download/database.py`: class docstring "One SQLite catalog for one output
  root; stored paths are always relative"; `encode_path()` raises
  `ValueError("Media is outside the database output directory: ...")` for
  files outside root; `media_files.path` is `UNIQUE`; `_write_index()`
  resolves conflicts with `ON CONFLICT(path) DO UPDATE`.

Consequence: two libraries (`/music/Lossless`, `/music/Lossy`) sharing one
SQLite file produce identical relative paths for the same track, and the
second library silently overwrites the first's row. **Today's workaround
(zero src changes): one `--database-path` per library** — documented in
README/compose. This works because each run's root == its output dir and the
per-library DB only ever sees that library's files.

If a shared DB (or better ergonomics) is wanted later, two options:

**Option A — per-command `--database-path` (small, recommended first step).**
`organize` and the `database` group read `settings.database.path` from
`config.yml` and have no flag override:

- `cli/commands/organize.py`: add
  `@click.option("--database-path", type=str, default=None)` and pass it to
  `MediaDatabase(...)` instead of `settings.database.path` (line ~89).
- `cli/commands/database.py`: same for `_database()` (line ~43-55); note the
  `scan` check `root.is_relative_to(db.root)` (line ~322) should then compare
  against the scan `--directory`, and `info`/`prune` need the same override.
- Today's stopgap without touching src/: per-library YAML profiles via the
  global `--config`/`GAMDL_CONFIG` option (documented in README).

**Option B — shared parent root (bigger).** Allow one DB indexed against a
common parent (e.g. `/music`) so library subdirs coexist in one index:

- `cli/config/models.py`: add `root: str | None = None` to `DatabaseConfig`.
- `cli/config/loader.py`: emit `database_root` in `click_default_map()`.
- `cli/options.py`: add `database_root` option to `RipOptions`.
- `cli/commands/runner.py`: pass
  `root=options.database_root or formatter.output_dir` to `MediaDatabase`.
- `download/database.py`: `SCHEMA_VERSION` bump + migration or documented
  re-scan (`_validate()` currently refuses any non-matching schema: "requires
  a fresh database"); existing relative paths were encoded against the old
  root, so an in-place migration would need `database scan` to rebuild.
- `find_by_media_id()` already filters rows by `is_relative_to(requested_root)`,
  so per-library lookups keep working once rows are parent-relative.

Also relevant for Atmos-in-place upgrades: `download/downloader.py`
(~line 1190) runs the codec-aware DB fast-skip only when
`codec is None and video_codec is None and not ask` (priority mode). In exact
`--song-codec atmos` mode, skipping is purely file-existence-based, and the
path templates don't encode codec — so an in-place Atmos re-pull would skip
existing AAC files at identical paths. A future tweak: let `required_codec`
fall back to the exact `codec` so the lookup becomes codec-aware in exact
mode too (in-place replacement would still need `--overwrite`).

### 2.2 What the in-flight upstream merge could affect

`git status` shows `src/gamdl/media/song/media.py` modified right now; the
5.x merge is mid-flight. After it lands:

- **Flags/commands**: if `cli/options.py` renames `--output-dir`,
  `--database-path`, `--song-codec`, or `cli/commands/*` change, update
  `docker-compose.yml` default command + examples and README snippets.
  Re-verify with: `docker compose run --rm gamdl rip --help`.
- **Lock message**: `gamdl-daily.sh` greps for
  `Another process is using this Apple Account device` — re-check
  `api/apple_music/app/state.py` after merge.
- **DB schema**: any change to `download/database.py` (`SCHEMA_VERSION`,
  root semantics) invalidates the "one DB per library" guidance — re-run the
  §2.1 analysis.
- **Build inputs**: new top-level dirs would need adding to the
  `Dockerfile` COPY list and the `Dockerfile.dockerignore` allowlist;
  `uv.lock` changes (revision/pins) and `native`/`vendor` submodule pin
  changes (`build_support/dependencies.json`) require a full image rebuild.
- **Python**: still fine while `requires-python` includes 3.13; if the fork
  ever bumps the floor above 3.13, change the two `FROM python:3.13-slim`
  lines and `UV_PYTHON`.

### 2.3 Operational remains (no code)

- `playlists/playlists.txt` contains only comments — the daily guard skips
  until real playlist URLs are added.
- `/mnt/z` is currently empty: switch `GAMDL_OUTPUT_DIR` to
  `/mnt/z/Media/Music` (and create `Lossless/Lossy/Atmos`) when the share is
  mounted and the consolidation layout is approved.
- First build pulls base images + crates + FetchContent archives; keep
  network available.
- Cron/systemd scheduling is intentionally NOT installed (user approval).

## 3. Build verification

Docker 29.10.1 + Compose v5.8.1 available on this host; a full
`docker build -f docker/Dockerfile` was executed as a test (see session
report for the outcome). `docker compose config` and `bash -n` pass on all
scripts.
