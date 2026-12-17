"""Nightly playlist-export refresh: regenerate every .m3u8 in /music/Playlists from CURRENT
Apple Music cloud playlist state, so exports never drift (gamdl's own incremental writer only
APPENDS — deletions/quarantines would otherwise leave stale/broken entries forever).

Match key: each export's #Gamdl-APPLE-MUSIC-ID header (pl.u-xxx global id) <-> cloud playlist
playParams.globalId (names get filesystem-sanitized differently, ids never lie).
Local mapping: track catalogId -> DB songs.title_id -> media_files.path, codec-tree priority
Lossless > Lossy > Atmos; tracks with no local file are skipped+counted (the rip pulls them).
Output format: gamdl headers preserved (so gamdl's incremental writer stays compatible) +
standard #EXTINF:<seconds>,<artist> - <title> entries (max Plex/Jellyfin/Navidrome parser
compatibility) + relative paths from the playlist file's directory (gamdl convention).
Files whose playlist no longer exists in cloud: left untouched + reported. Cloud playlists
without an export file: reported only (never create files implicitly).
READ-ONLY except the .m3u8 exports themselves (atomic temp+rename writes).

Invocation: ``python -m gamdl.librarysync.export``.

Shim replacement for ``cloudtools/playlist_export.py`` (thin pass-through)::

    #!/usr/bin/env python3
    # Thin shim: real implementation in gamdl.librarysync.export
    import sys

    from gamdl.librarysync.export import main

    if __name__ == "__main__":
        sys.exit(main(sys.argv[1:]))
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
from pathlib import Path

from gamdl.librarysync import session

TREE_PRIORITY = {"Lossless": 0, "Lossy": 1, "Atmos": 2}
MAX_OFFSET = 5000


def db_path() -> Path:
    return session.config_dir() / "media.sqlite3"


def playlist_dir() -> Path:
    return session.music_dir() / "Playlists"


def body_json(r):
    for attr in ("json", "data"):
        try:
            v = getattr(r, attr)
            d = v() if callable(v) else v
            if isinstance(d, (bytes, bytearray)):
                d = d.decode("utf-8", "replace")
            if isinstance(d, str):
                return json.loads(d)
            if isinstance(d, dict):
                return d
        except Exception:  # noqa: BLE001, S110
            pass
    return None


def parse_export(path: Path) -> tuple:
    """Return (gid, title, artist) from the gamdl header lines of an export."""
    gid = title = artist = None
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        if line.startswith("#Gamdl-APPLE-MUSIC-ID:"):
            gid = line.split(":", 1)[1].strip()
        elif line.startswith("#PLAYLIST:"):
            title = line.split(":", 1)[1].strip()
        elif line.startswith("#Gamdl-PLAYLIST-ARTIST:"):
            artist = line.split(":", 1)[1].strip()
    return gid, title, artist


def select_local_map(rows) -> dict:
    """title_id -> (tree rank, path); best codec-tree wins, path breaks ties."""
    local = {}
    for title_id, path in rows:
        tree = (path or "").split("/", 1)[0]
        rank = TREE_PRIORITY.get(tree, 9)
        cur = local.get(title_id)
        if cur is None or (rank, path) < (cur[0], cur[1]):
            local[title_id] = (rank, path)
    return local


def build_cloud_index(pls: list) -> dict:
    """Index cloud playlists by BOTH library id (p.*) and global id (pl.u-*):
    export headers carry either spelling depending on when gamdl wrote them."""
    cloud = {}
    for p in pls:
        attrs = p.get("attributes") or {}
        pp = attrs.get("playParams") or {}
        entry = {
            "pid": p.get("id"),
            "name": attrs.get("name"),
            "artist": attrs.get("artistName", ""),
        }
        if p.get("id"):
            cloud[str(p["id"])] = entry
        g = pp.get("globalId")
        if g:
            cloud[str(g)] = entry
    return cloud


def build_export_lines(gid: str, title, artist, attrs: list, local: dict,
                       music_root: Path, pldir: Path):
    """Pure export renderer. Returns (lines, written, unresolved)."""
    lines = [
        "#EXTM3U",
        f"#PLAYLIST:{title or ''}",
        f"#Gamdl-APPLE-MUSIC-ID:{gid}",
        f"#Gamdl-PLAYLIST-ARTIST:{artist or ''}",
    ]
    written = unresolved = 0
    for a in attrs:
        cat = str((a.get("playParams") or {}).get("catalogId") or "")
        hit = local.get(cat)
        if not hit:
            unresolved += 1
            continue
        rel = os.path.relpath(os.path.join(str(music_root), hit[1]), str(pldir))
        dur = int((a.get("durationInMillis") or 0) / 1000)
        credit = a.get("artistName") or artist or ""
        lines.append(f"#EXTINF:{dur},{credit} - {a.get('name', '')}")
        lines.append(rel.replace(os.sep, "/"))
        written += 1
    return lines, written, unresolved


async def fetch_all_tracks(api, pid: str):
    """Paginate /v1/me/library/playlists/{pid}/tracks. Returns list of track attrs.
    limit=100 (the endpoint 400s on 200); offset stepped manually."""
    from gamdl.api.exceptions import GamdlApiResponseError

    tracks, offset = [], 0
    while True:
        url = api._amp_url(
            f"/v1/me/library/playlists/{pid}/tracks?limit=100&offset={offset}"
        )
        r = await api.http.request(
            "GET", url, operation="playlist_tracks", headers=api.credentials.headers
        )
        if r.status_code != 200:
            raise GamdlApiResponseError(f"tracks HTTP {r.status_code} (offset {offset})")
        d = body_json(r) or {}
        batch = [
            x.get("attributes", {})
            for x in d.get("data", [])
            if x.get("type") == "library-songs"
        ]
        tracks += batch
        if len(batch) < 100:
            break
        offset += 100
        if offset > MAX_OFFSET:
            break
        await asyncio.sleep(0.3)
    return tracks


def load_local_map(db: Path | None = None) -> dict:
    db = db if db is not None else db_path()
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    rows = con.execute(
        "SELECT s.title_id, m.path FROM songs s JOIN media_files m ON m.file_id=s.file_id "
        "WHERE s.title_id IS NOT NULL"
    )
    return select_local_map(rows)


async def main_async(argv: list) -> int:
    pldir = playlist_dir()
    if not pldir.is_dir():
        print(f"FATAL: {pldir} missing")
        return 1
    files = sorted(pldir.glob("*.m3u8"))
    print(f"exports found: {len(files)} in {pldir}")

    local = load_local_map()
    print(f"DB catalog-id map: {len(local)} ids")

    async with await session.open_api() as api:
        page = await api.get_library_playlists(limit=100)
        pls = page.get("data") or []
        cloud = build_cloud_index(pls)
        print(f"cloud playlists: {len(pls)} -> {len(cloud)} id keys (p.* + pl.u-*)")

        used_pids, stats = set(), []
        for f in files:
            gid, title, artist = parse_export(f)
            if not gid or gid not in cloud:
                stats.append((f.name, "NO-CLOUD-MATCH", gid, 0, 0))
                print(f"  [skip] {f.name}: gid {gid} not in cloud — left untouched")
                continue
            cp = cloud[gid]
            try:
                attrs = await fetch_all_tracks(api, cp["pid"])
            except Exception as e:  # noqa: BLE001
                stats.append((f.name, f"FETCH-ERROR {e}", gid, 0, 0))
                print(f"  [error] {f.name}: {e}")
                continue
            used_pids.add(cp["pid"])
            lines, written, unresolved = build_export_lines(
                gid,
                title or cp["name"],
                artist or cp.get("artist", ""),
                attrs,
                local,
                session.music_dir(),
                pldir,
            )
            tmp = f.with_suffix(".m3u8.tmp")
            tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
            os.replace(tmp, f)
            stats.append((f.name, "ok", gid, written, unresolved))
            print(
                f"  [ok] {f.name}: {written} entries written, "
                f"{unresolved} unresolved (no local file)"
            )
            await asyncio.sleep(0.4)

        orphan_map = {}
        for c in cloud.values():
            if c["pid"] not in used_pids:
                orphan_map[c["pid"]] = c["name"]
        orphan_cloud = sorted(set(orphan_map.values()))
        print(f"\ncloud playlists WITHOUT an export file: {orphan_cloud or 'none'}")
        bad = [s for s in stats if s[1] != "ok"]
        tot_w = sum(s[3] for s in stats)
        tot_u = sum(s[4] for s in stats)
        print(
            f"SUMMARY: {len(stats) - len(bad)}/{len(stats)} regenerated | "
            f"entries {tot_w} written, {tot_u} unresolved | anomalies: {bad or 'none'}"
        )
        return 0


def main(argv: list | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    return asyncio.run(main_async(argv))


if __name__ == "__main__":
    sys.exit(main())