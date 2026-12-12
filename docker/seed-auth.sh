#!/usr/bin/env bash
# Seed the container config volume with a COPY of the host Apple auth state.
#
#   ./seed-auth.sh [path-to-apple-auth.json]
#
# Defaults to ~/.gamdl/apple-auth.json on the host (gamdl 5.x layout:
# src/gamdl/api/apple_music/app/state.py resolves the default to
# $HOME/.gamdl/apple-auth.json; older device directories are migrated by
# gamdl itself on first run). The original is never moved, renamed or
# deleted — only copied into the config volume's .gamdl/ directory.
#
# The destination honors GAMDL_CONFIG_DIR from docker/.env (default ./config),
# matching the /config bind mount in docker-compose.yml.
#
# Why a copy instead of mounting ~/.gamdl live?
#   - The host device lock (~/.gamdl/apple-auth.json.lock, grabbed briefly
#     every 10-30 min by the mm_watch probe) would otherwise collide with
#     container runs (gamdl takes the lock with timeout=0 and fails fast).
#   - The container then has its own lock file and cannot disturb host runs.
# Trade-off: if the host re-authenticates or Apple rotates the session,
# re-run this script to refresh the container copy. Token/session sharing
# between host and container is fine; just avoid long simultaneous runs
# (one authenticated process at a time — see README-docker.md).
#
# Alternative: interactive sign-in inside the container instead of copying:
#   docker compose run --rm gamdl auth
# (needs a TTY; writes to the config volume's .gamdl/apple-auth.json directly)
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="${1:-$HOME/.gamdl/apple-auth.json}"

# Resolve the same GAMDL_CONFIG_DIR the compose file would use: read .env
# (last wins, like compose variable substitution), else the default.
CONFIG_DIR="$(grep -E '^GAMDL_CONFIG_DIR=' "$HERE/.env" 2>/dev/null \
    | tail -n 1 | cut -d= -f2- || true)"
CONFIG_DIR="${CONFIG_DIR:-./config}"
[[ "$CONFIG_DIR" = /* ]] || CONFIG_DIR="$HERE/$CONFIG_DIR"

DEST_DIR="$CONFIG_DIR/.gamdl"
DEST="$DEST_DIR/apple-auth.json"

if [[ ! -f "$SRC" ]]; then
    echo "error: Apple auth file not found: $SRC" >&2
    echo "Run 'gamdl auth' on the host first, or sign in interactively:" >&2
    echo "  docker compose -f $HERE/docker-compose.yml run --rm gamdl auth" >&2
    exit 1
fi

mkdir -p "$DEST_DIR"
umask 077
cp "$SRC" "$DEST"
chmod 600 "$DEST"
# A stale lock file from the host would block container runs; never copy it.
rm -f "$DEST.lock"

echo "Copied $SRC -> $DEST"
echo "Note: the host file was left untouched. Re-run after host re-auth."
