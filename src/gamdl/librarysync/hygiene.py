"""Library hygiene tools (offline filesystem scans + read-only catalog audits).

Subcommands (``python -m gamdl.librarysync.hygiene <sub> ...``):

  ``scope``       Scope integrity audit: file artist/title vs catalog-entry
                  artist/title.  Flags scope entries whose catalog_id resolves
                  to a DIFFERENT song than the file on disk (wrong-variant
                  matches: album-vs-live, remix-vs-original,
                  same-title-different-artist).
                  [was scope-audit.py]
  ``lyrics``      Library-wide lyric audit (read-only): embedded-lyric status
                  per media file under Music/{Atmos,Lossless,Lossy}, joined
                  with sibling .lrc sidecars; detail CSV.
                  [was lyric-audit.py]
  ``sidecar``     Sidecar removal (owner rule 2026-12-16: remove ALL .lrc
                  whose sibling media carries embedded lyrics; kept when the
                  sibling has no embed or there is no sibling). Flags:
                  --execute (default: dry run).
                  [was sidecar-remove.py]
  ``timing``      Re-classify scope songs by ACTUAL TTML timing (fixes
                  timing=None misread).
                  [was timing-truth.py]

A bare invocation whose first token starts with ``-`` is treated as
``sidecar`` (matches the original sidecar-remove.py flag-first usage).

Shim replacements (thin pass-throughs), e.g. for ``sidecar-remove.py``::

    #!/usr/bin/env python3
    # Thin shim: real implementation in gamdl.librarysync.hygiene
    import sys

    from gamdl.librarysync.hygiene import main

    if __name__ == "__main__":
        sys.exit(main(sys.argv[1:]))
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import datetime
import json
import os
import re
import struct
import sys
from collections import Counter, defaultdict
from pathlib import Path

from gamdl.librarysync import session

# --- scope-audit / timing-truth -------------------------------------------
SCOPE_PATH_DEFAULT = "refetch-scope-r31.json"
MISMATCHES_NAME = "scope-audit-mismatches.json"
TIMING_OUT_NAME = "timing-truth-results.json"
TIMING = re.compile(rb'itunes:timing="(\w+)"')

# --- lyric-audit ------------------------------------------------------------
TREES = ["Atmos", "Lossless", "Lossy"]
HEAD = 24 * 1024 * 1024  # m4a head read (moov is faststart-at-top)
DBL = re.compile(rb"[^\s<>]<\d{2}:\d{2}\.\d{2}><\d{2}:")
LYRIC_AUDIT_CSV_DEFAULT = "/home/margey/projects/gamdl/library-cleanup/lyric-audit-detail.csv"

# --- sidecar-remove ----------------------------------------------------------
MEDIA_ROOT_DEFAULT = "/mnt/strm/Media/Music"
SIDECAR_LOG_DEFAULT = (
    "/home/margey/projects/gamdl/library-cleanup/lrc-sidecar-removal-log-20261216.csv"
)
# Owner rule (2026-12-16, supersedes the CJK-hardcode version): remove ALL
# .lrc sidecars whose sibling media carries embedded lyrics — no language or
# format exclusions ("just remove all since there's no edge case unless
# there's no embedded lrc"). Sidecars are KEPT when the sibling has no embed
# (the sidecar is the only record) or when there is no sibling media.
SIDECAR_STRICT = re.compile(rb"[<\[]\d{2}:\d{2}")
SIDECAR_HEAD = 8 * 1024 * 1024


def scope_path() -> Path:
    return session.artifacts_dir() / SCOPE_PATH_DEFAULT


def mismatches_path() -> Path:
    return session.artifacts_dir() / MISMATCHES_NAME


def timing_out_path() -> Path:
    return session.artifacts_dir() / TIMING_OUT_NAME


def lyric_audit_csv() -> Path:
    return Path(os.environ.get("LIBRARYSYNC_LYRIC_AUDIT_CSV") or LYRIC_AUDIT_CSV_DEFAULT)


def sidecar_log_path() -> Path:
    return Path(os.environ.get("LIBRARYSYNC_SIDECAR_LOG") or SIDECAR_LOG_DEFAULT)


# --- pure helpers: scope audit ----------------------------------------------

def file_artist_title(path: str) -> tuple:
    parts = path.split("/Music/")[-1].split("/")
    artist = parts[1]
    fname = parts[-1]
    title = re.sub(r"^[0-9]{1,3}[\s._-]+", "", fname).rsplit(".", 1)[0]
    return artist, title


def norm(s) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def compare_artist_title(f_artist: str, f_title: str, c_artist: str, c_title: str):
    """Return None when the file matches the catalog entry, else the mismatch
    kind (``ARTIST`` or ``TITLE``)."""
    na, nc = norm(f_artist), norm(c_artist)
    artist_ok = na == nc or na in nc or nc in na
    title_ok = norm(f_title) == norm(c_title)
    if artist_ok and title_ok:
        return None
    return "ARTIST" if not artist_ok else "TITLE"


def catalog_entry(payload: dict) -> tuple:
    """(artist, title) from a /v1/catalog/songs response payload."""
    a = payload.get("data", [{}])[0].get("attributes", {})
    pp = a.get("playParams", {}) or {}
    c_artist = a.get("artistName") or pp.get("artistName") or ""
    c_title = pp.get("title", "") or a.get("name", "")
    return c_artist, c_title


# --- pure helpers: lyric audit ----------------------------------------------

def m4a_embed(head: bytes):
    """Find \\xa9lyr atom: [size][\\xa9lyr][payload]. Return payload or None."""
    idx = 0
    while True:
        i = head.find(b"\xa9lyr", idx)
        if i < 4:
            return None
        size = struct.unpack(">I", head[i - 4 : i])[0]
        if 16 < size < 10_000_000 and i - 4 + size <= len(head):
            # FIX (r31): return ANY valid ©lyr payload — the old guard
            # (b"[" in payload or b"LLRC") dropped PLAIN (untimed) lyrics and
            # misclassified 176 sidecar siblings as "none" on 2026-12-16.
            return head[i + 4 : i - 4 + size]
        idx = i + 4


def classify(payload):
    if payload is None:
        return "none"
    txt = payload.decode("utf-8", "replace")
    if DBL.search(payload):
        return "broken-doubletag"
    words = len(re.findall(r"<\d{2}:\d{2}", txt))
    if words:
        stripped = re.sub(r"<[^>]*>", "", txt)
        return "wordtags-spaced" if stripped.count(" ") > 10 else "wordtags-nospace"
    if "[" in txt and ":" in txt:
        return "line-level-lrc"
    return "plain-text"


def flac_embed_head(head: bytes) -> str:
    if b"LYRICS" in head or b"Lyrics" in head:
        return "has-lyrics-comment"
    return "none"


def flac_embed(path) -> str:
    with open(path, "rb") as f:
        head = f.read(4 * 1024 * 1024)
    return flac_embed_head(head)


def mp3_embed_head(head: bytes) -> str:
    return "USLT" if b"USLT" in head else "none"


def mp3_embed(path) -> str:
    with open(path, "rb") as f:
        head = f.read(2 * 1024 * 1024)
    return mp3_embed_head(head)


def iter_tree_files(root: Path):
    """Yield (dirpath, filenames) under root, skipping @eaDir/Playlists dirs."""
    for dp, dn, fn in os.walk(str(root)):
        if "@eaDir" in dp or "Playlists" in dp:
            continue
        yield dp, fn


def media_status_of(path: str, head_size: int = HEAD):
    """Embedded-lyric status for one media file (m4a/flac/mp3)."""
    ext = path.rsplit(".", 1)[-1].lower() if "." in path else ""
    if ext == "m4a":
        with open(path, "rb") as fh:
            head = fh.read(head_size)
        st = classify(m4a_embed(head))
        if st == "none" and len(head) == head_size:
            # moov bigger than head? full scan fallback
            with open(path, "rb") as fh:
                st = classify(m4a_embed(fh.read()))
    elif ext == "flac":
        st = flac_embed(path)
    elif ext == "mp3":
        st = mp3_embed(path)
    else:
        return None
    return st


def sibling_status(p: str):
    stem = p[:-4]
    return next((stem + e for e in (".m4a", ".flac", ".mp3") if os.path.exists(stem + e)), None)


# --- pure helpers: sidecar removal -------------------------------------------

def sidecar_embed_state(path: str) -> str:
    """none | plain | SYNCED | unreadable — lyrics-atom head read, no decode.

    ©lyr (m4a) atoms only — faithful to the executed 2026-12-16 owner-rule
    gate; a flac/mp3 sibling reads "none" (its sidecar is kept as the only
    record). The library had no sidecars with flac/mp3 siblings at execution.
    """
    try:
        with open(path, "rb") as fh:
            head = fh.read(SIDECAR_HEAD)
    except OSError:
        return "unreadable"
    payload = m4a_embed(head)
    if payload is None:
        return "none"
    return "SYNCED" if SIDECAR_STRICT.search(payload) else "plain"


def select_sidecar_targets(root, trees=TREES):
    """Walk the codec trees and classify .lrc sidecars (owner rule).

    Returns (targets, keep_no_embed, keep_orphan):
      targets       — [(path, sibling, state)]; sibling carries embeds → remove
      keep_no_embed — [(path, sibling, state)]; sidecar is the only record
      keep_orphan   — [path]; no sibling media
    """
    targets, keep_no_embed, keep_orphan = [], [], []
    for tree in trees:
        tree_root = os.path.join(str(root), tree)
        if not os.path.isdir(tree_root):
            continue
        for dp, fn in iter_tree_files(Path(tree_root)):
            for f in fn:
                if not f.endswith(".lrc"):
                    continue
                p = os.path.join(dp, f)
                sib = sibling_status(p)
                if sib is None:
                    keep_orphan.append(p)
                    continue
                st = sidecar_embed_state(sib)
                if st in ("plain", "SYNCED"):
                    targets.append((p, sib, st))
                else:
                    keep_no_embed.append((p, sib, st))
    return targets, keep_no_embed, keep_orphan


def remove_sidecars(targets, log_file, mode_label: str) -> None:
    """Write the removal log CSV BEFORE deleting; then delete each file.

    targets: [(path, sibling_media, embed_state)] — the executed owner-rule
    shape; log columns match the 2026-12-16 removal record.
    """
    with open(log_file, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(
            [
                "# lrc sidecar removal (owner rule: sibling carries embedded lyrics)",
                datetime.datetime.now().isoformat(timespec="minutes"),
                f"mode={mode_label}",
            ]
        )
        w.writerow(["path", "sibling_media", "embed_state", "bytes", "mtime"])
        for p, sib, st in targets:
            o = os.stat(p)
            w.writerow(
                [
                    p,
                    sib or "",
                    st,
                    o.st_size,
                    datetime.datetime.fromtimestamp(o.st_mtime).isoformat(timespec="seconds"),
                ]
            )
            os.remove(p)


# --- pure helpers: timing truth ------------------------------------------------

def classify_timing(ttml: str):
    """Return (truth, timing_attr, begins) for one syllable-lyrics TTML."""
    tb = ttml.encode()
    m = TIMING.search(tb)
    timing_val = m.group(1).decode() if m else "absent"
    begins = len(re.findall(rb'begin="', tb))
    if timing_val == "Word" or (begins and b"<smil" in tb):
        return "word-synced", timing_val, begins
    if begins > 0 or timing_val == "Line":
        return "line-synced", timing_val, begins
    return "plain", timing_val, begins


# --- async runners -------------------------------------------------------------

async def run_scope() -> int:
    with open(scope_path()) as f:
        scope = json.load(f)
    mismatches = []
    async with await session.open_api() as api:
        for i, o in enumerate(scope):
            cid = str(o.get("catalog_id", ""))
            f_artist, f_title = file_artist_title(o["path"])
            try:
                payload = await api.get_song(cid)
                c_artist, c_title = catalog_entry(payload)
            except Exception as e:  # noqa: BLE001
                mismatches.append(
                    {
                        "path": o["path"],
                        "file": f"{f_artist} - {f_title}",
                        "cat": cid,
                        "catalog": f"FETCH-FAIL {type(e).__name__}",
                        "kind": "FETCH",
                    }
                )
                continue
            kind = compare_artist_title(f_artist, f_title, c_artist, c_title)
            if kind:
                mismatches.append(
                    {
                        "path": o["path"],
                        "file": f"{f_artist} - {f_title}",
                        "cat": cid,
                        "catalog": f"{c_artist} - {c_title}",
                        "kind": kind,
                    }
                )
            if (i + 1) % 50 == 0:
                print(f"  ...{i + 1}/{len(scope)}", flush=True)
    with open(mismatches_path(), "w") as f:
        json.dump(mismatches, f, indent=1)
    print(f"\nMISMATCHES: {len(mismatches)} of {len(scope)}")
    for m in mismatches:
        print(f"  [{m['kind']}] {m['path'].split('/Music/')[-1][:58]}")
        print(f"         file: {m['file']}")
        print(f"         cat {m['cat']}: {m['catalog']}")
    return 0


def run_lyrics() -> int:
    root = session.music_root()
    media_status = {}  # path -> status
    rows = []
    counts = Counter()
    by_month = defaultdict(Counter)

    for tree in TREES:
        tree_root = root / tree
        if not tree_root.is_dir():
            continue
        for dp, fn in iter_tree_files(tree_root):
            for f in sorted(fn):
                p = os.path.join(dp, f)
                st = media_status_of(p)
                if st is None:
                    continue
                media_status[p] = st
                counts[st] += 1
                m = datetime.datetime.fromtimestamp(os.path.getmtime(p)).strftime("%Y-%m")
                by_month[m][st] += 1
                rows.append((p, st))

    # sidecar join
    lrc_rows = []
    lrc_stats = Counter()
    for tree in TREES:
        tree_root = root / tree
        if not tree_root.is_dir():
            continue
        for dp, fn in iter_tree_files(tree_root):
            for f in fn:
                if not f.endswith(".lrc"):
                    continue
                p = os.path.join(dp, f)
                sib = sibling_status(p)
                sib_st = media_status.get(sib, "no-sibling-media")
                lrc_stats[sib_st] += 1
                lrc_rows.append((p, sib_st))

    print("=== MEDIA embedded-lyric status (whole library) ===")
    for k, v in counts.most_common():
        print(f"  {k}: {v}")
    print("\n=== by mtime month ===")
    for m in sorted(by_month):
        print(f"  {m}: {dict(by_month[m])}")
    print("\n=== .lrc sidecars vs sibling media embed status ===")
    for k, v in lrc_stats.most_common():
        print(f"  sibling={k}: {v}")

    # detail CSV
    out = lyric_audit_csv()
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["media_path", "embed_status"])
        w.writerows(rows)
        w.writerow([])
        w.writerow(["lrc_path", "sibling_embed_status"])
        w.writerows(lrc_rows)
    print(f"\ndetail CSV: {out}")

    # show any non-good statuses (paths)
    print("\n=== non-good embeds (paths, up to 20 each) ===")
    for st in counts:
        if st in ("broken-doubletag", "wordtags-nospace", "none", "plain-text", "line-level-lrc"):
            paths = [p for p, s in rows if s == st][:20]
            print(f"--- {st} ({counts[st]}):")
            for p in paths:
                print(f"  {p}")
    return 0


def run_sidecar(argv: list) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--execute", action="store_true", help="actually delete (default: dry run)")
    a = ap.parse_args(argv)

    root = session.music_root()
    targets, keep_no_embed, keep_orphan = select_sidecar_targets(root)

    mode = "EXECUTE" if a.execute else "DRY-RUN"
    print(
        f"{mode}: {len(targets)} sidecars to remove (sibling carries embedded "
        f"lyrics), {len(keep_no_embed)} kept (sibling has NO embed — sidecar "
        f"is only record), {len(keep_orphan)} kept (orphan, no sibling media)"
    )
    for p, sib, st in keep_no_embed[:12]:
        print(f"  KEEP-NOEMBED [{st:4}] {p.replace(str(root), '')}")
    for p in keep_orphan[:8]:
        print(f"  KEEP-ORPHAN       {p.replace(str(root), '')}")
    if not a.execute:
        for p, sib, st in targets[:5]:
            print(f"  e.g. REMOVE [{st:4}] {p.replace(str(root), '')}")
        return 0
    if not targets:
        print("nothing to remove")
        return 0

    log_file = sidecar_log_path()
    log_file.parent.mkdir(parents=True, exist_ok=True)
    remove_sidecars(targets, log_file, "owner-rule")
    print(f"log written: {log_file}")
    rem = sum(
        1
        for tree in TREES
        for dp, fn in iter_tree_files(session.music_root() / tree)
        for f in fn
        if f.endswith(".lrc")
    )
    print(f"remaining .lrc in trees: {rem} (expect kept: {len(keep_no_embed) + len(keep_orphan)})")
    return 0


async def run_timing() -> int:
    scope = json.loads(scope_path().read_text())
    results = []
    async with await session.open_api() as api:
        for i, o in enumerate(scope):
            cid = str(o.get("catalog_id", ""))
            rec = {"catalog_id": cid, "path": o["path"], "tree": o["tree"]}
            try:
                payload = await api.get_syllable_lyrics(cid, language="en-US")
                ttml = None
                for r in payload.get("data", []):
                    t = (r.get("attributes") or {}).get("ttml")
                    if t:
                        ttml = t if isinstance(t, str) else t.decode()
                if not ttml:
                    rec["truth"] = "no-ttml"
                else:
                    truth, timing_val, begins = classify_timing(ttml)
                    rec["truth"] = truth
                    rec["timing_attr"] = timing_val
                    rec["begins"] = begins
            except Exception as e:  # noqa: BLE001
                rec["truth"] = f"error: {type(e).__name__}"
            results.append(rec)
            if (i + 1) % 40 == 0:
                print(f"  ...{i + 1}/{len(scope)}", flush=True)
    dist = Counter(r["truth"] for r in results)
    timing_out_path().write_text(json.dumps({"results": results, "dist": dict(dist)}, indent=1))
    print("TRUTH DISTRIBUTION:", dict(dist))
    for r in results:
        if r["truth"] in ("line-synced", "word-synced"):
            print(f"  REALLY-SYNCED {r['truth']:12} {r['path'].split('/Music/')[-1][:60]}")
    return 0


SUBCOMMANDS = {
    "scope": run_scope,
    "scope-audit": run_scope,
    "lyrics": run_lyrics,
    "lyric-audit": run_lyrics,
    "sidecar": None,
    "sidecar-remove": None,
    "timing": run_timing,
    "timing-truth": run_timing,
}


async def main_async(argv: list) -> int:
    if not argv or argv[0].startswith("-"):
        # flag-first invocation: original sidecar-remove.py behaviour
        return run_sidecar(argv)
    sub = argv[0]
    if sub not in SUBCOMMANDS:
        print(
            "usage: hygiene.py [scope | lyrics | sidecar [--all|--safe ...] | timing]",
            file=sys.stderr,
        )
        return 2
    if sub in ("sidecar", "sidecar-remove"):
        return run_sidecar(argv[1:])
    fn = SUBCOMMANDS[sub]
    result = fn()
    if asyncio.iscoroutine(result):
        result = await result
    return result


def main(argv: list | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    return asyncio.run(main_async(argv))


if __name__ == "__main__":
    sys.exit(main())