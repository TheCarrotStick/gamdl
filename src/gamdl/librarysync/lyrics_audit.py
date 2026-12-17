"""Lyrics-availability check v2 (read-only, resumable).
v2 fixes: http client RAISES on non-2xx (no resp.status attribute);
syllable-404 now falls through to the regular lyrics endpoint.
Input : /artifacts/none-lyrics-check-input.json
Output: /artifacts/none-lyrics-check-results.json (resumes from existing)

Invocation: ``python -m gamdl.librarysync.lyrics_audit``.

Shim replacement for ``cloudtools/none-lyrics-check.py`` (thin pass-through)::

    #!/usr/bin/env python3
    # Thin shim: real implementation in gamdl.librarysync.lyrics_audit
    import sys

    from gamdl.librarysync.lyrics_audit import main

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
from pathlib import Path

from gamdl.librarysync import session

TIMING = re.compile(rb'itunes:timing="(\w+)"')
GOOD = {"word-synced", "line-synced", "plain", "no-lyrics"}


def log(*a) -> None:
    print(*a, file=sys.stderr, flush=True)


def input_path() -> Path:
    return session.artifacts_dir() / "none-lyrics-check-input.json"


def output_path() -> Path:
    return session.artifacts_dir() / "none-lyrics-check-results.json"


def ttml_of(body_text: str):
    """First non-empty attributes.ttml from a lyrics payload (bytes or None)."""
    j = json.loads(body_text)
    for r in j.get("data") or []:
        t = (r.get("attributes") or {}).get("ttml")
        if t:
            return t.encode() if isinstance(t, str) else t
    return None


def classify_ttml(tb: bytes) -> str:
    m = TIMING.search(tb)
    timing = m.group(1) if m else b""
    if timing == b"Word":
        return "word-synced"
    # FIX (r31): itunes:timing="None" means UNSYNCED — \w+ used to match it
    # and misclassify plain songs as line-synced (163/190 scope contamination).
    if timing and timing not in (b"None", b"none"):
        return "line-synced"
    if re.search(rb"<p [^>]*begin=", tb):
        return "line-synced"
    return "plain"


def merge_entries(data: dict) -> list:
    """All check entries across the input's match buckets."""
    return (
        data["matched"]
        + data.get("disambiguated", [])
        + data.get("pass3", [])
        + data.get("fuzzy", [])
    )


def load_resume(out: Path | None = None) -> dict:
    """catalog_id -> record for previously classified (GOOD) rows."""
    out = out if out is not None else output_path()
    done = {}
    if out.exists():
        try:
            prev = json.loads(out.read_text())
            done = {
                r["catalog_id"]: r
                for r in prev.get("results", [])
                if r.get("class") in GOOD
            }
            log(f"resuming: {len(done)} already classified")
        except Exception:  # noqa: BLE001, S110
            pass
    return done


def build_result(e: dict, cls: str, detail: str = "") -> dict:
    return {
        "path": e["path"],
        "catalog_id": e["catalog_id"],
        "class": cls,
        "title": e.get("title", ""),
        "tree": e.get("tree", ""),
        "detail": detail,
    }


def write_results(out: Path, results: list, total: int) -> None:
    out.write_text(
        json.dumps(
            {
                "generated": datetime.now(timezone.utc).isoformat(),
                "done": len(results),
                "total": total,
                "results": results,
            },
            ensure_ascii=False,
            indent=1,
        )
    )


async def try_fetch(api, path: str):
    url = api._amp_url(path)
    try:
        resp = await api.http.request(
            "GET", url, operation="lyrics_check", headers=api.credentials.headers
        )
        return resp.text, None
    except Exception as ex:  # noqa: BLE001
        return None, str(ex)


async def classify_song(api, cid: str, storefront: str) -> tuple:
    """(class, detail) for one catalog song: syllable first, regular fallback."""
    cls, detail = "", ""
    txt, err = await try_fetch(
        api, f"/v1/catalog/{storefront}/songs/{cid}/syllable-lyrics?l=en-US"
    )
    if txt is not None:
        tb = ttml_of(txt)
        cls = classify_ttml(tb) if tb else ""
    # any syllable failure (404/other) OR empty ttml -> try regular endpoint
    if cls == "":
        txt2, err2 = await try_fetch(api, f"/v1/catalog/{storefront}/songs/{cid}/lyrics?l=en-US")
        if txt2 is not None:
            tb2 = ttml_of(txt2)
            cls = classify_ttml(tb2) if tb2 else "no-lyrics"
        elif err2 and "404" in err2:
            cls = "no-lyrics"
        else:
            cls, detail = "error", (err2 or err or "")[:120]
    return cls, detail


async def main_async(argv: list) -> int:
    inp, out = input_path(), output_path()
    data = json.loads(inp.read_text())
    entries = merge_entries(data)
    done = load_resume(out)
    todo = [e for e in entries if e["catalog_id"] not in done]
    log(f"total {len(entries)}, to check {len(todo)}")
    results = list(done.values())
    async with await session.open_api() as api:
        for i, e in enumerate(todo, 1):
            cid = e["catalog_id"]
            cls, detail = await classify_song(api, cid, api.storefront)
            results.append(build_result(e, cls, detail))
            if i % 50 == 0:
                log(f"  ...{i}/{len(todo)}")
                write_results(out, results, len(entries))
            await asyncio.sleep(0.8)
    write_results(out, results, len(entries))
    log("DONE classes:", dict(Counter(r["class"] for r in results)))
    return 0


def main(argv: list | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    return asyncio.run(main_async(argv))


if __name__ == "__main__":
    sys.exit(main())