"""Karaoke APM cloud-playlist sync (runs inside the gamdl image).

Reads /artifacts/karaoke-songs.json (host scan by karaoke-playlist.py: songs
with embedded synced enhanced-LRC lyrics + catalog ids), maps catalog ids ->
cloud library ids via the inventory snapshot, then reconciles the APM
"Karaoke" library playlist:
  - creates it when missing (POST /v1/me/library/playlists, owner-approved
    2026-12-16: "create an APM playlist for karaoke ... synced there and
    locally")
  - adds songs not yet present (POST /v1/me/library/playlists/{pid}/tracks,
    batches of 50, ~1s pacing, rate-limit retry)
  - reports stale members (never removes: no documented library-playlist
    removal endpoint; removals are owner-manual)
Finally writes the #Gamdl-APPLE-MUSIC-ID header into
/music/Playlists/Karaoke.m3u8 so the nightly playlist_export.py regenerates
it from cloud state like every other export (playlist_export indexes the
cloud playlist by BOTH p.* id and pl.u-* globalId; we write the p.* id).

Modes: default = full reconcile; --canary = ensure playlist + add exactly ONE
song + verify via the tracks endpoint + stop.

Read-only against the library itself; the ONLY mutation target is the
Karaoke playlist (create + add items).

Invocation: ``python -m gamdl.librarysync.karaoke [--canary]``.

Shim replacement for ``cloudtools/karaoke-sync.py`` (thin pass-through)::

    #!/usr/bin/env python3
    # Thin shim: real implementation in gamdl.librarysync.karaoke
    import sys

    from gamdl.librarysync.karaoke import main

    if __name__ == "__main__":
        sys.exit(main(sys.argv[1:]))
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from gamdl.librarysync import session

PL_NAME = "Karaoke"
BATCH = 50


def selection_path() -> Path:
    return session.artifacts_dir() / "karaoke-songs.json"


def inventory_path() -> Path:
    return session.artifacts_dir() / "cloud-inventory-after.json"


def snapshot_age_hours(path, now=None) -> float | None:
    """Age of a snapshot file in hours; None when the file is missing."""
    if not os.path.exists(path):
        return None
    now = now or datetime.now(timezone.utc).timestamp()
    return max(0.0, (now - os.path.getmtime(path)) / 3600.0)


# Snapshot-staleness guard (r31 lesson): karaoke-sync resolves membership
# from cloud-inventory-after.json — after bulk library changes (adds/deletes)
# a stale snapshot silently undercounts additions (198 adds registered only
# 5 until the snapshot was refreshed). Warn loudly; never fatal (sync is
# additive and safe — the risk is missed additions, not wrong deletions).
SNAPSHOT_MAX_AGE_HOURS = 24.0


def m3u8_path() -> Path:
    return session.music_dir() / "Playlists" / "Karaoke.m3u8"


def log(*a) -> None:
    print(*a, file=sys.stderr, flush=True)


def all_songs(o):
    """Recursively collect every dict nested in a JSON structure."""
    if isinstance(o, list):
        return [x for x in o if isinstance(x, dict)]
    if isinstance(o, dict):
        out = []
        for v in o.values():
            out += all_songs(v)
        return out
    return []


def build_catalog_map(inventory) -> dict:
    """catalog_id -> library_id from an inventory snapshot (first wins)."""
    cat2lib = {}
    for s in all_songs(inventory):
        if s.get("catalog_id") and s.get("track_number") is not None:
            cat2lib.setdefault(str(s["catalog_id"]), s["library_id"])
    return cat2lib


def plan_members(songs: list, cat2lib: dict) -> tuple[list, list]:
    """Map selection songs to library ids; returns (lib_ids, unmapped)."""
    lib_ids, unmapped = [], []
    for s in songs:
        cid = str(s.get("catalog_id") or "")
        lid = cat2lib.get(cid)
        if lid:
            lib_ids.append(lid)
        else:
            unmapped.append(s.get("label") or s.get("rel"))
    return lib_ids, unmapped


def diff_members(lib_ids: list, existing: list) -> tuple[list, list]:
    """Returns (to_add, stale) — stale is report-only (never removed)."""
    existing_set = set(existing)
    adds = [x for x in lib_ids if x not in existing_set]
    stale = [x for x in existing if x not in set(lib_ids)]
    return adds, stale


def render_m3u8_with_gid(text: str, pid: str) -> str:
    """Replace/insert the #Gamdl-APPLE-MUSIC-ID header line (pure)."""
    out, seen = [], False
    for ln in text.splitlines():
        if ln.startswith("#Gamdl-APPLE-MUSIC-ID:"):
            out.append(f"#Gamdl-APPLE-MUSIC-ID:{pid}")
            seen = True
        else:
            out.append(ln)
    if not seen:
        idx = next((i for i, ln in enumerate(out) if ln.startswith("#PLAYLIST:")), 0)
        out.insert(idx + 1, f"#Gamdl-APPLE-MUSIC-ID:{pid}")
    return "\n".join(out) + "\n"


def write_m3u8_header(pid: str, path: Path | None = None) -> None:
    path = path if path is not None else m3u8_path()
    if not path.exists():
        log(f"WARN: {path} missing — run karaoke-playlist.py first")
        return
    rendered = render_m3u8_with_gid(path.read_text(encoding="utf-8"), pid)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(rendered)
    os.replace(tmp, str(path))
    log(f"m3u8 gid header set: {pid}")


async def req(api, method: str, path: str, body=None, operation: str = "karaoke_sync"):
    """Returns (status_code, text_or_None). Raises auth errors."""
    from gamdl.api.exceptions import (
        GamdlApiResponseError,
        GamdlAuthenticationError,
        GamdlRateLimitError,
    )

    url = api._amp_url(path)
    try:
        resp = await api.http.request(
            method, url, operation=operation, headers=api.credentials.headers, json=body
        )
        return resp.status_code, resp.text
    except GamdlAuthenticationError:
        raise
    except GamdlRateLimitError:
        raise
    except GamdlApiResponseError as e:
        msg = str(e)
        code = 404 if "404" in msg else (429 if "rate limit" in msg.lower() else 0)
        return code, msg
    except Exception as e:  # noqa: BLE001
        return 0, f"{type(e).__name__}: {str(e)[:120]}"


async def find_playlist(api):
    async for pl in api.iter_library_playlists(limit=100):
        attrs = pl.get("attributes") or {}
        if (attrs.get("name") or "").strip() == PL_NAME:
            return pl
    return None


async def current_members(api, pid: str):
    """Existing member library-ids (paginated)."""
    ids, offset = [], 0
    while True:
        st, txt = await req(
            api,
            "GET",
            f"/v1/me/library/playlists/{pid}/tracks?limit=100&offset={offset}",
            operation="karaoke_tracks",
        )
        if st != 200:
            log(f"tracks GET http {st}: {(txt or '')[:100]}")
            return ids, None
        try:
            d = json.loads(txt)
        except Exception:  # noqa: BLE001
            return ids, None
        batch = [x for x in (d.get("data") or []) if x.get("type") == "library-songs"]
        ids += [x.get("id") for x in batch if x.get("id")]
        if len(batch) < 100:
            return ids, d
        offset += 100
        if offset > 20000:
            break
        await asyncio.sleep(0.5)
    return ids, None


async def add_items(api, pid: str, lib_ids: list):
    """POST batches of BATCH; returns (added_ok, added_fail)."""
    ok = fail = 0
    for i in range(0, len(lib_ids), BATCH):
        chunk = lib_ids[i : i + BATCH]
        body = {"data": [{"id": x, "type": "library-songs"} for x in chunk]}
        for attempt in range(4):
            st, txt = await req(
                api,
                "POST",
                f"/v1/me/library/playlists/{pid}/tracks",
                body=body,
                operation="karaoke_add",
            )
            if st in (200, 201, 202, 204):
                ok += len(chunk)
                break
            if st == 429 or "rate limit" in (txt or "").lower():
                await asyncio.sleep(5 * (attempt + 1))
                continue
            log(f"add batch @{i} failed http {st}: {(txt or '')[:120]}")
            fail += len(chunk)
            break
        else:
            fail += len(chunk)
        await asyncio.sleep(1.0)
    return ok, fail


async def ensure_playlist(api):
    """Find or create the Karaoke playlist; returns playlist dict."""
    pl = await find_playlist(api)
    if pl:
        log(f"playlist exists: {pl.get('id')}")
        return pl
    body = {
        "attributes": {
            "name": PL_NAME,
            "description": (
                "Every library song with embedded synced (enhanced-LRC) "
                "lyrics — auto-mirrored from local by karaoke-sync.py"
            ),
        }
    }
    st, txt = await req(
        api, "POST", "/v1/me/library/playlists", body=body, operation="karaoke_create"
    )
    if st not in (200, 201):
        log(f"CREATE FAILED http {st}: {(txt or '')[:200]}")
        return None
    try:
        d = json.loads(txt)
        created = (d.get("data") or [{}])[0]
        log(f"created playlist: {created.get('id')}")
        return created
    except Exception as e:  # noqa: BLE001
        log(f"create response unparseable: {e}")
        return None


async def main_async(argv: list) -> int:
    canary = "--canary" in argv
    sel = json.loads(selection_path().read_text())
    songs = sel.get("songs", [])
    log(f"selection: {len(songs)} songs (unmapped at scan: {sel.get('unmapped')})")

    inv_path = inventory_path()
    age = snapshot_age_hours(inv_path)
    if age is None:
        print(
            f"ERROR: inventory snapshot missing: {inv_path} — run the inventory "
            "enumeration first (python -m gamdl.librarysync.inventory rich)",
            file=sys.stderr,
        )
        return 2
    if age > SNAPSHOT_MAX_AGE_HOURS:
        log(
            f"WARNING: inventory snapshot is {age:.1f}h old — refresh it after "
            "bulk library changes before syncing, or new items will not join "
            "the playlist (r31: 198 adds registered only 5 on a stale snapshot)"
        )

    inv = json.loads(inv_path.read_text())
    cat2lib = build_catalog_map(inv)
    log(f"inventory map: {len(cat2lib)} catalog->library entries")

    lib_ids, unmapped = plan_members(songs, cat2lib)
    if unmapped:
        log(f"UNMAPPED {len(unmapped)} (no cloud library item): {unmapped[:5]}")

    async with await session.open_api() as api:
        pl = await ensure_playlist(api)
        if not pl:
            return 1
        pid = pl.get("id")
        existing, _ = await current_members(api, pid)
        log(f"current members: {len(existing)}")
        adds, stale = diff_members(lib_ids, existing)
        log(f"to add: {len(adds)} | stale (report-only): {len(stale)}")

        if canary:
            if not adds:
                log("CANARY: nothing to add — playlist already in sync")
            else:
                one = adds[0]
                ok, fail = await add_items(api, pid, [one])
                after, _ = await current_members(api, pid)
                verified = one in set(after)
                log(
                    f"CANARY: add {one} -> {'ok+verified' if verified and ok else 'FAILED'}"
                    f" (members now {len(after)})"
                )
        else:
            ok, fail = await add_items(api, pid, adds)
            log(f"added: {ok} | failed: {fail}")
            after, _ = await current_members(api, pid)
            log(f"members after: {len(after)}")

        write_m3u8_header(pid)
    log(f"DONE canary={canary} ts={datetime.now(timezone.utc).isoformat()}")
    return 0


def main(argv: list | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    return asyncio.run(main_async(argv))


if __name__ == "__main__":
    sys.exit(main())