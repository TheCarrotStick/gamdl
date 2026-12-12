#!/usr/bin/env bash
# Daily unattended gamdl playlist run for cron / systemd timers.
#
#   crontab example (04:30 daily; do NOT install without approval):
#   30 4 * * * /home/margey/Documents/projects/gamdl/docker/gamdl-daily.sh
#
# Behaviour:
#   - Runs `docker compose run --rm gamdl` (default command rips
#     /playlists/playlists.txt). Extra CLI args passed to this script
#     replace the default command, e.g.:
#       ./gamdl-daily.sh rip https://music.apple.com/us/playlist/.../pl.xxx --no-progress
#   - Appends timestamped output to logs/gamdl-YYYY-MM-DD.log.
#   - Skips the run when playlists.txt has no active (non-comment) lines.
#   - Retries (up to 3 attempts, 90 s apart) ONLY on Apple Account device
#     lock contention ("Another process is using this Apple Account device"),
#     e.g. while a host-side probe holds ~/.gamdl/apple-auth.json.lock.
#   - Optional notify hook: set GAMDL_NOTIFY_CMD to a shell command run on
#     non-zero exit, e.g.
#       GAMDL_NOTIFY_CMD='/usr/bin/notify-send "gamdl" "daily run failed"'
#
# Exit code: gamdl's own (0 = no failures, 1 = failures occurred).
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
COMPOSE_FILE="$HERE/docker-compose.yml"
PLAYLISTS_FILE="$HERE/playlists/playlists.txt"
LOG_DIR="$HERE/logs"
LOG_FILE="$LOG_DIR/gamdl-$(date +%F).log"
MAX_ATTEMPTS=3
LOCK_RETRY_SLEEP=90

mkdir -p "$LOG_DIR"

log() { printf '%s %s\n' "$(date -Is)" "$*" >>"$LOG_FILE"; }

# Guard: nothing to do?
if [[ ! -f "$PLAYLISTS_FILE" ]] || ! grep -qvE '^\s*(#|$)' "$PLAYLISTS_FILE"; then
    log "playlists.txt missing or empty — nothing to rip; skipping."
    exit 0
fi

attempt=1
status=1
while :; do
    log "=== attempt $attempt/$MAX_ATTEMPTS: docker compose run --rm gamdl $* ==="
    set +e
    (cd "$HERE" && docker compose -f "$COMPOSE_FILE" run --rm gamdl "$@") \
        >>"$LOG_FILE" 2>&1
    status=$?
    set -e
    if [[ $status -eq 0 ]]; then
        log "run finished: OK"
        break
    fi
    # Retry only while the Apple Account device lock is held by another
    # process (e.g. the host-side watcher's single-request probes).
    if [[ $attempt -lt $MAX_ATTEMPTS ]] \
        && tail -n 20 "$LOG_FILE" | grep -q "Another process is using this Apple Account device"; then
        log "device lock busy; retrying in ${LOCK_RETRY_SLEEP}s"
        sleep "$LOCK_RETRY_SLEEP"
        attempt=$((attempt + 1))
        continue
    fi
    log "run finished: FAILED (exit $status)"
    break
done

if [[ $status -ne 0 && -n "${GAMDL_NOTIFY_CMD:-}" ]]; then
    eval "$GAMDL_NOTIFY_CMD" >>"$LOG_FILE" 2>&1 || true
fi

exit "$status"
