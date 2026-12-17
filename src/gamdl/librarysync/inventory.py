"""Inventory enumeration tools (read-only library GETs).

Subcommands (``python -m gamdl.librarysync.inventory <sub> ...``):

  ``album_map``
      Full library-album enumeration -> stdout JSON {albums, count}
      (library_id + name + artist per album). Deletion batches include
      album-kind items (l.*) and the song-centric inventories carry no
      album ids. [was album-map-enumerate.py]

  ``rich`` (default, no subcommand)
      Rich cloud-song enumeration for PRECISE reconciliation: keeps
      artistName + albumName + name + catalog_id per library song (the slim
      enumerate_after.py dropped artist/album). Paged ~1/s-free (read-only
      GETs).  Output: JSON on stdout (the shim redirected it to
      /artifacts/cloud-songs-rich.json).  [was cloud_songs_rich.py]

  ``album_tracks <library_id>``
      Focused: dump one library album's tracklist (names) + count.
      [was album_tracks.py]

  ``check_gone <kind> <lid> [<lid> ...] [<kind2> <lid> ...]``
      Read-only check: is a library item still present?  Prints
      PRESENT / GONE(404) / <error> per item. No mutations.
      [was check_gone.py]

Shim replacements (thin pass-throughs), e.g. for ``cloud_songs_rich.py``::

    #!/usr/bin/env python3
    # Thin shim: real implementation in gamdl.librarysync.inventory
    import sys

    from gamdl.librarysync.inventory import main

    if __name__ == "__main__":
        sys.exit(main(sys.argv[1:]))
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
from collections import Counter
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

from gamdl.librarysync import session

LIMIT = 100
KIND_PATH = {
    "songs": "songs",
    "albums": "albums",
    "playlists": "playlists",
    "music-videos": "music-videos",
}
_OFFSET_RE = re.compile(r"offset=(\d+)")


def log(*a) -> None:
    print(*a, file=sys.stderr, flush=True)


def cat_id(res):
    """Catalog id of a library-song resource (relationships.catalog.data[0])."""
    try:
        d = res["relationships"]["catalog"]["data"]
        return d[0]["id"] if d else None
    except (KeyError, IndexError, TypeError):
        return None


def rich_song_record(r: dict) -> dict:
    """One inventory row from a library-songs page resource."""
    a = r.get("attributes") or {}
    return {
        "library_id": r.get("id"),
        "catalog_id": cat_id(r),
        "name": a.get("name"),
        "artist": a.get("artistName"),
        "album": a.get("albumName"),
    }


def parse_next_offset(next_url, current: int) -> int:
    """Next pagination offset from the ``next`` link (fallback: current+LIMIT)."""
    if next_url:
        m = _OFFSET_RE.search(str(next_url))
        if m:
            return int(m.group(1))
        try:
            qs = parse_qs(urlparse(str(next_url)).query)
            if "offset" in qs:
                return int(qs["offset"][0])
        except (ValueError, TypeError):
            pass
    return current + LIMIT


def parse_check_gone_args(argv: list) -> list:
    """Group ids under the current kind (a token that is a known kind
    switches kind).  Raises ValueError with the original usage message."""
    if not argv:
        raise ValueError("usage: check_gone.py <kind> <lid> [<lid> ...] [<kind2> <lid> ...]")
    pairs = []
    cur = None
    for a in argv:
        if a in KIND_PATH:
            cur = a
        else:
            if cur is None:
                raise ValueError(f"id {a} given before any kind")
            pairs.append((cur, a))
    return pairs


async def run_rich() -> int:
    out = {
        "generated": datetime.now(timezone.utc).astimezone().isoformat(),
        "purpose": "rich cloud songs (artist+album+title+catalog) for precise reconciliation",
        "songs": [],
    }
    async with await session.open_api() as api:
        offset, total = 0, None
        while True:
            page = await api.get_library_songs(offset=offset, limit=LIMIT, include="catalog")
            data = page.get("data", [])
            if total is None:
                total = (page.get("meta") or {}).get("total")
            for r in data:
                out["songs"].append(rich_song_record(r))
            log(f"  ...{len(out['songs'])}/{total}")
            nxt = page.get("next")
            if not data or not nxt:
                break
            offset = parse_next_offset(nxt, offset)
            if total is not None and len(out["songs"]) >= total:
                break
    out["total"] = total
    out["count"] = len(out["songs"])
    json.dump(out, sys.stdout, ensure_ascii=False)
    log(f"DONE songs={len(out['songs'])}/{total}")
    return 0


async def run_album_tracks(lid: str) -> int:
    async with await session.open_api() as api:
        url = api._amp_url(f"/v1/me/library/albums/{lid}/tracks")
        names = []
        while url:
            resp = await api.http.request(
                "GET", url, operation="lib_album_tracks", headers=api.credentials.headers
            )
            body = json.loads(resp.text)
            for s in body.get("data", []):
                names.append((s.get("attributes") or {}).get("name"))
            url = (body.get("links") or {}).get("next")
            if url and not url.startswith("http"):
                url = api._amp_url(url)
        print(f"{lid}: {len(names)} tracks")
        for n in names:
            print(f"   {n}")
        dups = {k: v for k, v in Counter(names).items() if v > 1}
        print(f"duplicate names: {dups or 'none'}")
        return 0


async def run_check_gone(args: list) -> int:
    pairs = parse_check_gone_args(args)
    from gamdl.api.exceptions import GamdlApiResponseError

    async with await session.open_api() as api:
        for kind, lid in pairs:
            url = api._amp_url(f"/v1/me/library/{KIND_PATH[kind]}/{lid}")
            try:
                resp = await api.http.request(
                    "GET", url, operation="check_gone", headers=api.credentials.headers
                )
                body = json.loads(resp.text)
                nm = ((body.get("data") or [{}])[0].get("attributes") or {}).get("name", "?")
                print(f"{lid} [{kind}] -> PRESENT ({nm})")
            except GamdlApiResponseError as e:
                print(f"{lid} [{kind}] -> {'GONE (404)' if '404' in str(e) else 'ERR: ' + str(e)[:80]}")
            except Exception as e:  # noqa: BLE001
                print(f"{lid} [{kind}] -> {type(e).__name__}: {str(e)[:80]}")
        return 0


ALBUM_LIMIT = 25


async def run_album_map() -> int:
    """Full library-album enumeration -> stdout JSON {albums, count}.

    Needed because deletion batches include album-kind items (l.*) and the
    song-centric rich inventory has no album ids. (was album-map-enumerate.py)
    """
    albums = []
    async with await session.open_api() as api:
        url = api._amp_url(f"/v1/me/library/albums?limit={ALBUM_LIMIT}&offset=0")
        pages = 0
        while url and pages < 200:
            resp = await api.http.request(
                "GET", url, operation="lib_albums", headers=api.credentials.headers
            )
            body = json.loads(resp.text)
            for r in body.get("data", []):
                a = r.get("attributes", {})
                albums.append({
                    "library_id": r.get("id"),
                    "name": a.get("name", ""),
                    "artist": a.get("artistName", ""),
                })
            pages += 1
            url = body.get("next")
            if url and not url.startswith("http"):
                url = api._amp_url(url)
            if pages % 20 == 0:
                log(f"  ...{pages} pages, {len(albums)} albums")
    json.dump({"albums": albums, "count": len(albums)}, sys.stdout, ensure_ascii=False)
    log(f"DONE pages={pages} albums={len(albums)}")
    return 0


async def main_async(argv: list) -> int:
    if not argv or argv[0] in ("rich", "songs-rich"):
        return await run_rich()
    if argv[0] in ("album_map", "album-map"):
        return await run_album_map()
    if argv[0] in ("album_tracks", "album-tracks"):
        if len(argv) < 2:
            print("usage: album_tracks.py <lid>", file=sys.stderr)
            return 2
        return await run_album_tracks(argv[1])
    if argv[0] in ("check_gone", "check-gone"):
        try:
            return await run_check_gone(argv[1:])
        except ValueError as e:
            print(str(e), file=sys.stderr)
            return 2
    print(
        "usage: inventory.py [rich | album_map | album_tracks <lid> | "
        "check_gone <kind> <lid> ...]",
        file=sys.stderr,
    )
    return 2


def main(argv: list | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    return asyncio.run(main_async(argv))


if __name__ == "__main__":
    sys.exit(main())