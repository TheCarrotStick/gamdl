"""APM catalog search / lookup tools (read-only catalog GETs, not library).

Subcommands (``python -m gamdl.librarysync.catalog_search <sub> ...``):

  ``search <term> [types]`` (default — any invocation whose first argument is
      not ``lyrics`` is a search)
      Catalog search probe. types default: songs,albums.
      [was apm-search.py]

  ``lyrics <catalog_id> [snippet_chars]``
      Dump APM raw lyrics for a catalog song: regular + syllable(TTML).
      [was apm-lyrics.py]

Shim replacements (thin pass-throughs), e.g. for ``apm-search.py``::

    #!/usr/bin/env python3
    # Thin shim: real implementation in gamdl.librarysync.catalog_search
    import sys

    from gamdl.librarysync.catalog_search import main

    if __name__ == "__main__":
        sys.exit(main(sys.argv[1:]))
"""

from __future__ import annotations

import asyncio
import json
import sys
from urllib.parse import quote

from gamdl.librarysync import session


def parse_search_args(argv: list) -> tuple:
    """Return (term, types); raises ValueError when no term is given."""
    if not argv:
        raise ValueError("usage: apm-search.py <term> [types]")
    term = argv[0]
    types = argv[1] if len(argv) > 1 else "songs,albums"
    return term, types


def parse_lyrics_args(argv: list) -> tuple:
    """Return (catalog_id, snippet_chars); raises ValueError when missing."""
    if not argv:
        raise ValueError("usage: apm-lyrics.py <catalog_id> [snippet_chars]")
    sid = argv[0]
    n = int(argv[1]) if len(argv) > 1 else 600
    return sid, n


def format_search_results(body: dict) -> list:
    """Pure renderer for a /v1/catalog/<storefront>/search response."""
    out = []
    results = body.get("results") or {}
    for rtype, group in results.items():
        data = group.get("data", []) if isinstance(group, dict) else []
        out.append(f"== {rtype}: {len(data)}")
        for r in data:
            a = r.get("attributes") or {}
            rid = r.get("id")
            if rtype == "songs":
                out.append(
                    f"  id={rid} {a.get('artistName')!r} | {a.get('name')!r} "
                    f"| album={a.get('albumName')!r}"
                )
            elif rtype == "albums":
                out.append(f"  id={rid} {a.get('artistName')!r} | {a.get('name')!r}")
            else:
                out.append(f"  id={rid} {a.get('name')!r}")
    return out


def format_lyrics(reg, syl, n: int) -> list:
    """Pure renderer for the regular + syllable lyrics payloads."""
    out = ["=== regular lyrics ==="]
    if isinstance(reg, dict):
        for r in reg.get("data") or []:
            a = r.get("attributes") or {}
            txt = a.get("ttml") or a.get("text") or json.dumps(a)[:n]
            out.append(repr(str(txt)[:n]))
    else:
        out.append(str(reg))
    out.append("=== syllable lyrics (TTML head) ===")
    if isinstance(syl, dict):
        for r in syl.get("data") or []:
            a = r.get("attributes") or {}
            txt = a.get("ttml") or ""
            out.append(repr(str(txt)[:n]))
            out.append(f"--- keys: {list(a.keys())}")
    else:
        out.append(str(syl))
    return out


async def run_search(term: str, types: str) -> int:
    async with await session.open_api() as api:
        url = api._amp_url(
            f"/v1/catalog/{api.storefront}/search"
            f"?term={quote(term)}&types={types}&limit=25"
        )
        resp = await api.http.request(
            "GET", url, operation="apm_search", headers=api.credentials.headers
        )
        body = json.loads(resp.text)
    for line in format_search_results(body):
        print(line)
    return 0


async def run_lyrics(sid: str, n: int) -> int:
    async with await session.open_api() as api:
        try:
            url = api._amp_url(f"/v1/catalog/{api.storefront}/songs/{sid}/lyrics?l=en-US")
            resp = await api.http.request(
                "GET", url, operation="lyrics", headers=api.credentials.headers
            )
            reg = json.loads(resp.text)
        except Exception as e:  # noqa: BLE001
            reg = f"ERR {e}"
        try:
            url2 = api._amp_url(
                f"/v1/catalog/{api.storefront}/songs/{sid}/syllable-lyrics?l=en-US"
            )
            resp2 = await api.http.request(
                "GET", url2, operation="syl_lyrics", headers=api.credentials.headers
            )
            syl = json.loads(resp2.text)
        except Exception as e:  # noqa: BLE001
            syl = f"ERR {e}"
    for line in format_lyrics(reg, syl, n):
        print(line)
    return 0


async def main_async(argv: list) -> int:
    if argv and argv[0] == "lyrics":
        try:
            sid, n = parse_lyrics_args(argv[1:])
        except (ValueError, IndexError) as e:
            print(str(e), file=sys.stderr)
            return 2
        return await run_lyrics(sid, n)
    try:
        term, types = parse_search_args(argv)
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return 2
    return await run_search(term, types)


def main(argv: list | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    return asyncio.run(main_async(argv))


if __name__ == "__main__":
    sys.exit(main())