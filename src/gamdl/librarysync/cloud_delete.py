"""Phase E: APM cloud-library deletion (canary + throttled batch).
Input:  /tools/deletion-batch.json  — [{"library_id": "...", "kind": "songs|albums|playlists|music-videos",
        "title": "...", "artist": "...", "class": "...", "reason": "..."}]
Modes:  --canary <library_id>   delete exactly one, print result
        --batch                 delete all in file, ~1/s, pause every 50, abort on auth errors
Log:    /artifacts/cloud-deletion-log.csv (appended; ts,kind,library_id,title,artist,class,reason,status,http)
Runs inside the gamdl image: /opt/gamdl/venv/bin/python /tools/cloud_delete.py --canary <id>

Invocation: ``python -m gamdl.librarysync.cloud_delete canary <library_id>``
or ``python -m gamdl.librarysync.cloud_delete batch``.

Shim replacement for ``cloudtools/cloud_delete.py`` (thin pass-through)::

    #!/usr/bin/env python3
    # Thin shim: real implementation in gamdl.librarysync.cloud_delete
    import sys

    from gamdl.librarysync.cloud_delete import main

    if __name__ == "__main__":
        sys.exit(main(sys.argv[1:]))
"""

from __future__ import annotations

import asyncio
import csv
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from gamdl.librarysync import session

KIND_PATH = {
    "songs": "songs",
    "albums": "albums",
    "playlists": "playlists",
    "music-videos": "music-videos",
}
DELETE_OK_CODES = (200, 202, 204)
DELETE_LOG_HEADER = [
    "ts",
    "kind",
    "library_id",
    "title",
    "artist",
    "class",
    "reason",
    "status",
    "http",
]


def batch_path() -> Path:
    return session.tools_dir() / "deletion-batch.json"


def log_path() -> Path:
    return session.artifacts_dir() / "cloud-deletion-log.csv"


def log_row(entry: dict, log: Path | None = None) -> None:
    log = log if log is not None else log_path()
    log.parent.mkdir(parents=True, exist_ok=True)
    new = not log.exists()
    with open(log, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(DELETE_LOG_HEADER)
        w.writerow(
            [
                datetime.now(timezone.utc).astimezone().isoformat(),
                entry.get("kind", ""),
                entry.get("library_id", ""),
                entry.get("title", ""),
                entry.get("artist", ""),
                entry.get("class", ""),
                entry.get("reason", ""),
                entry.get("status", ""),
                entry.get("http", ""),
            ]
        )


def normalize_args(argv: list) -> tuple[str | None, str | None]:
    """Return ``(mode, library_id)``; mode is None when unrecognized.

    Accepts both ``canary``/``--canary`` and ``batch``/``--batch`` spellings.
    HARD GUARD: never fall through to batch on an unrecognized/missing mode
    (the r13 bug: a canary id fell through and deleted the whole file).
    """
    args = list(argv)
    if args:
        args[0] = args[0].lstrip("-")
    if not args or args[0] not in ("canary", "batch"):
        return None, None
    mode = args[0]
    lid = args[1] if len(args) > 1 else None
    return mode, lid


def load_batch(path: Path | None = None) -> list:
    path = path if path is not None else batch_path()
    return json.loads(path.read_text(encoding="utf-8"))


def validate_items(items: list) -> list:
    """Reject malformed deletion-batch entries with a clear error.

    Returns the items unchanged when every entry carries a known ``kind``
    and a ``library_id``; raises ``ValueError`` otherwise (the standalone
    script would have died with a bare KeyError mid-batch).
    """
    for n, item in enumerate(items, 1):
        if not isinstance(item, dict):
            raise ValueError(f"deletion-batch entry {n} is not an object")
        kind = item.get("kind")
        if kind not in KIND_PATH:
            raise ValueError(f"deletion-batch entry {n}: unknown kind {kind!r}")
        if not item.get("library_id"):
            raise ValueError(f"deletion-batch entry {n}: missing library_id")
    return items


def rich_inventory_path() -> Path:
    return session.artifacts_dir() / "cloud-songs-rich.json"


def album_children(title, artist, rich_songs) -> list:
    """Song records belonging to an album item (album-name + artist match).

    Artist-aware on purpose: the same album title can exist under different
    artists (r31 "Thrive" collision — SLANDER vs Casting Crowns); a cascade
    preflight must not sweep the wrong artist's songs into the report.
    """
    out = []
    tl, al = (title or "").lower(), (artist or "").lower()
    for s in rich_songs:
        if (s.get("album") or "").lower() != tl:
            continue
        sa = (s.get("artist") or "").lower()
        if al and sa and al not in sa and sa not in al:
            continue
        out.append(s)
    return out


def preflight_cascade(items: list, log=print) -> None:
    """Report child songs for album-kind batch items.

    r31 lesson: APM album-item deletion CASCADES to child song items (the
    MONTERO canary killed the CMBYN song). Operational gate: canary-delete
    ONE album, re-enumerate, verify every keeper song under a deleted album
    survived — then batch. Best-effort: skips quietly when no rich inventory
    snapshot exists.
    """
    try:
        rich = json.loads(rich_inventory_path().read_text())
    except (OSError, json.JSONDecodeError):
        log("preflight: no rich inventory snapshot — cascade check skipped "
            "(canary-verify album deletes manually)")
        return
    songs = rich.get("songs", [])
    flagged = 0
    for it in items:
        if it.get("kind") != "albums":
            continue
        children = album_children(it.get("title"), it.get("artist"), songs)
        if children:
            flagged += 1
            names = ", ".join((c.get("name") or "?") for c in children[:4])
            log(f"preflight: album '{it.get('title')}' has {len(children)} "
                f"child song(s): {names}{'...' if len(children) > 4 else ''}")
    if flagged:
        log("preflight: ALBUM DELETES CASCADE TO CHILD SONGS — canary one "
            "album, verify keeper songs survived, then batch (r31 lesson)")


def find_item(items: list, library_id: str):
    return next((i for i in items if i["library_id"] == library_id), None)


def status_for_response(status_code: int) -> tuple[str, int]:
    """Map a DELETE response code to (status, http) for the log."""
    if status_code in DELETE_OK_CODES:
        return "ok", status_code
    return f"http-{status_code}", status_code


async def delete_one(api, item: dict, log: Path | None = None) -> str:
    from gamdl.api.exceptions import (
        GamdlApiResponseError,
        GamdlAuthenticationError,
        GamdlRateLimitError,
    )

    kind = item["kind"]
    lid = item["library_id"]
    path = f"/v1/me/library/{KIND_PATH[kind]}/{lid}"
    url = api._amp_url(path)
    try:
        resp = await api.http.request(
            "DELETE",
            url,
            operation=f"delete_library_{kind.rstrip('s')}",
            headers=api.credentials.headers,
        )
        status, http = status_for_response(resp.status_code)
    except GamdlRateLimitError as e:
        status, http = "rate-limited", 429
        wait = float(getattr(e, "retry_after", None) or 5)
        print(f"rate-limited on {lid}; sleeping {wait}s", file=sys.stderr)
        await asyncio.sleep(wait)
        raise
    except GamdlAuthenticationError:
        status, http = "AUTH-ERROR-ABORT", 401
        raise
    except GamdlApiResponseError as e:
        msg = str(e)
        if "404" in msg:
            status, http = "already-gone", 404
        else:
            status, http = f"error:{type(e).__name__}:{msg[:100]}", ""
    except Exception as e:  # noqa: BLE001
        status, http = f"error:{type(e).__name__}:{str(e)[:80]}", ""
    log_row({**item, "status": status, "http": http}, log)
    print(f"[{status}] {kind} {lid} — {item.get('title', '?')[:60]}", file=sys.stderr, flush=True)
    return status


async def verify_gone(api, kind: str, lid: str) -> str:
    """Kind-aware post-delete verification: GET the library item back.
    404 => gone. (The old code always used get_library_song, which 404s for
    album ids regardless of whether the delete worked — a false 'gone'.)"""
    from gamdl.api.exceptions import GamdlApiResponseError

    url = api._amp_url(f"/v1/me/library/{KIND_PATH[kind]}/{lid}")
    try:
        resp = await api.http.request(
            "GET", url, operation="verify_library_item", headers=api.credentials.headers
        )
        return "STILL-PRESENT" if resp.status_code == 200 else f"unexpected-http-{resp.status_code}"
    except GamdlApiResponseError as e:
        return "gone (404)" if "404" in str(e) else f"verify-error: {str(e)[:60]}"
    except Exception as e:  # noqa: BLE001
        return f"verify-error: {type(e).__name__}"


async def delete_with_retry(api, item: dict, log: Path | None = None, attempts: int = 4) -> str:
    """delete_one with retry on transient/rate-limit failures (owner rule:
    'transient Apple API failures: retry a few times'). Returns status string.
    Raises GamdlAuthenticationError so the caller can abort the batch."""
    from gamdl.api.exceptions import GamdlApiResponseError, GamdlRateLimitError

    last = None
    for attempt in range(1, attempts + 1):
        try:
            return await delete_one(api, item, log)
        except GamdlRateLimitError as e:
            last = "rate-limited"
            wait = float(getattr(e, "retry_after", None) or 5)
            print(
                f"rate-limited on {item.get('library_id')}; "
                f"retry {attempt}/{attempts} in {wait}s",
                file=sys.stderr,
                flush=True,
            )
            await asyncio.sleep(wait)
        except GamdlApiResponseError as e:
            # 404 => already gone (idempotent); other API errors retry
            if "404" in str(e):
                return "already-gone"
            last = f"error:{str(e)[:80]}"
            print(
                f"api error on {item.get('library_id')}: {str(e)[:80]} "
                f"(retry {attempt}/{attempts})",
                file=sys.stderr,
                flush=True,
            )
            await asyncio.sleep(2 * attempt)
    log_row({**item, "status": last, "http": ""}, log)
    return last


async def main_async(argv: list) -> int:
    mode, lid = normalize_args(argv)
    if mode is None:
        print("usage: cloud_delete.py canary <library_id> | batch", file=sys.stderr)
        return 2
    from gamdl.api.exceptions import GamdlAuthenticationError

    try:
        items = validate_items(load_batch())
    except (ValueError, json.JSONDecodeError) as e:
        print(f"bad deletion batch file: {e}", file=sys.stderr)
        return 2
    preflight_cascade(items)
    async with await session.open_api() as api:
        if mode == "canary":
            if lid is None:
                print("canary requires a library_id", file=sys.stderr)
                return 2
            item = find_item(items, lid)
            if item is None:
                print(f"canary id {lid} not in batch file", file=sys.stderr)
                return 2
            st = await delete_one(api, item)
            verify = await verify_gone(api, item.get("kind", "albums"), lid)
            print(f"CANARY RESULT: delete={st} verify={verify}", flush=True)
            return 0 if st in ("ok", "already-gone") and verify.startswith("gone") else 1
        # batch
        done = ok = 0
        for n, item in enumerate(items, 1):
            try:
                st = await delete_with_retry(api, item)
            except GamdlAuthenticationError:
                print("AUTH ERROR — aborting batch", file=sys.stderr)
                log_row(
                    {
                        "kind": item.get("kind"),
                        "library_id": item.get("library_id"),
                        "class": "ABORT",
                        "reason": "auth error mid-batch",
                        "status": "abort",
                    }
                )
                break
            done += 1
            if st == "ok":
                ok += 1
                await asyncio.sleep(1.05)  # ~1/s throttle
                if n % 50 == 0:
                    print(f"--- pause after {n} deletes ---", file=sys.stderr, flush=True)
                    await asyncio.sleep(30)
        print(f"BATCH DONE: processed {done}/{len(items)}, ok={ok}", flush=True)
        return 0


def main(argv: list | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    return asyncio.run(main_async(argv))


if __name__ == "__main__":
    sys.exit(main())