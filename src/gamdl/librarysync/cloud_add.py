"""Library-ADD tool (owner-directed 2026-12-12): POST catalog song ids into the
Apple Music library. Mechanism (community-confirmed):
    POST https://api.music.apple.com/v1/me/library?ids[songs]=<catalog-id>[,<id>...]
Modes:
  --canary <catalog_id>   add ONE song, trying header variants until one works;
                          then verify via library re-fetch
  --batch                 add everything in /artifacts/add-plan.json (~1/s),
                          skipping the canary id; log to cloud-addition-log.csv

Invocation: ``python -m gamdl.librarysync.cloud_add [canary|batch] ...``.

Shim replacement for ``cloudtools/cloud_add.py`` (thin pass-through)::

    #!/usr/bin/env python3
    # Thin shim: real implementation in gamdl.librarysync.cloud_add
    import sys

    from gamdl.librarysync.cloud_add import main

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
from urllib.parse import quote

from gamdl.librarysync import session

ADD_URL = "https://api.music.apple.com/v1/me/library"
ADD_LOG_HEADER = [
    "ts",
    "catalog_id",
    "name",
    "album",
    "status",
    "http",
    "variant",
]
# Album ids used for fast canary verification (owner artifacts, 2026-12-12).
CANARY_ALBUM_MAP = {"DW-BTE": "l.gnfO82t", "HA-O-Deluxe": "l.JQ3bTGC"}


def plan_path() -> Path:
    return session.artifacts_dir() / "add-plan.json"


def log_path() -> Path:
    return session.artifacts_dir() / "cloud-addition-log.csv"


def variant_file() -> Path:
    return session.artifacts_dir() / "add-variant.txt"


def log_row(entry: dict, log: Path | None = None) -> None:
    """Append one CSV row; write the header first when the log is new."""
    log = log if log is not None else log_path()
    log.parent.mkdir(parents=True, exist_ok=True)
    new = not log.exists()
    with open(log, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(ADD_LOG_HEADER)
        w.writerow(
            [
                datetime.now(timezone.utc).astimezone().isoformat(),
                entry.get("catalog_id", ""),
                entry.get("name", ""),
                entry.get("album", ""),
                entry.get("status", ""),
                entry.get("http", ""),
                entry.get("variant", ""),
            ]
        )


def headers_for(creds, variant: str) -> dict:
    """Build the library-POST headers for one auth-header variant."""
    h = {"authorization": f"Bearer {creds.developer_token}"}
    if variant == "cookie":
        h["cookie"] = f"media-user-token={creds.media_user_token}"
    elif variant == "music-user-token":
        h["Music-User-Token"] = creds.media_user_token
    elif variant == "both":
        h["cookie"] = f"media-user-token={creds.media_user_token}"
        h["Music-User-Token"] = creds.media_user_token
    h["origin"] = "https://music.apple.com"
    return h


def load_plan(path: Path | None = None) -> list:
    path = path if path is not None else plan_path()
    return json.loads(path.read_text(encoding="utf-8"))


def find_plan_item(plan: list, catalog_id: str):
    return next((p for p in plan if str(p["catalog_id"]) == catalog_id), None)


def already_added_ids(log: Path | None = None) -> set:
    """Catalog ids already logged with status ``ok`` (batch skip set)."""
    log = log if log is not None else log_path()
    already = set()
    if log.exists():
        with open(log, encoding="utf-8") as f:
            for r in csv.DictReader(f):
                if r.get("status") == "ok":
                    already.add(str(r.get("catalog_id")))
    return already


def read_chosen_variant(path: Path | None = None) -> str:
    path = path if path is not None else variant_file()
    if path.exists():
        return path.read_text(encoding="utf-8").strip() or "cookie"
    return "cookie"


def normalize_args(argv: list) -> list:
    """Accept both ``canary`` and ``--canary`` spellings (as the shim did)."""
    args = list(argv)
    if args:
        args[0] = args[0].lstrip("-")  # accept "canary" or "--canary"
    return args


async def try_add(api, catalog_id: str, variant: str) -> int:
    url = f"{ADD_URL}?{quote('ids[songs]')}={catalog_id}"
    resp = await api.http.request(
        "POST",
        url,
        operation="add_to_library",
        headers=headers_for(api.credentials, variant),
    )
    return resp.status_code


async def _verify_canary(api, item: dict, cid: str):
    """The song should now appear (album tracks first, full scan fallback)."""
    await asyncio.sleep(3)
    found = None
    alb_id = CANARY_ALBUM_MAP.get(item["album"])
    try:
        if alb_id:
            async for t in api.iter_album_tracks(alb_id, is_library=True, limit=100):
                if str(t.get("id")) == cid:
                    found = t
                    break
    except Exception as e:  # noqa: BLE001
        print(
            f"album-track verify unavailable ({type(e).__name__}), full scan...",
            flush=True,
        )
    if found is None:
        try:
            async for s in api.iter_library_songs(limit=100):
                cat = None
                try:
                    d = s["relationships"]["catalog"]["data"]
                    cat = d[0]["id"] if d else None
                except (KeyError, IndexError, TypeError):
                    pass
                if str(cat) == cid:
                    found = s
                    break
        except Exception as e:  # noqa: BLE001
            print(f"verify scan error: {type(e).__name__}", flush=True)
    return found


async def _run_canary(api, plan: list, cid: str) -> int:
    from gamdl.api.exceptions import (
        GamdlApiResponseError,
        GamdlAuthenticationError,
    )

    item = find_plan_item(plan, cid)
    if item is None:
        print(f"canary id {cid} not in add-plan", file=sys.stderr)
        return 2
    chosen = None
    for variant in ("cookie", "music-user-token", "both"):
        try:
            code = await try_add(api, cid, variant)
            print(f"variant={variant} -> HTTP {code}", flush=True)
            chosen = variant
            log_row(
                {
                    "catalog_id": cid,
                    "name": item["name"],
                    "album": item["album"],
                    "status": "ok" if 200 <= code < 300 else f"http-{code}",
                    "http": code,
                    "variant": variant,
                }
            )
            break
        except GamdlAuthenticationError as e:
            print(f"variant={variant} -> AUTH REJECTED: {str(e)[:80]}", flush=True)
        except GamdlApiResponseError as e:
            print(f"variant={variant} -> HTTP ERROR: {str(e)[:120]}", flush=True)
        except Exception as e:  # noqa: BLE001
            print(
                f"variant={variant} -> {type(e).__name__}: {str(e)[:100]}", flush=True
            )
    if chosen is None:
        print("CANARY: all header variants rejected", flush=True)
        return 1
    variant_file().write_text(chosen, encoding="utf-8")
    # verify: the song should now appear in the library
    found = await _verify_canary(api, item, cid)
    print(
        f"CANARY RESULT: variant={chosen} "
        f"verify={'FOUND in library' if found else 'NOT FOUND (may lag; check album)'}",
        flush=True,
    )
    return 0 if found else 3


async def _run_batch(api, plan: list, canary_id: str | None) -> int:
    from gamdl.api.exceptions import (
        GamdlApiResponseError,
        GamdlAuthenticationError,
        GamdlRateLimitError,
    )

    variant = read_chosen_variant()
    print(f"batch header variant: {variant}", file=sys.stderr)
    done = skipped = 0
    already = already_added_ids()
    print(f"batch: {len(already)} already-added ids will be skipped", file=sys.stderr)
    for n, item in enumerate(plan, 1):
        cid = str(item["catalog_id"])
        if cid == canary_id or cid in already:
            skipped += 1
            continue
        code = None
        status = ""
        http = ""
        for attempt in range(1, 5):  # transient/rate-limit retry (owner rule)
            try:
                code = await try_add(api, cid, variant)
                status = "ok" if 200 <= code < 300 else f"http-{code}"
                break
            except GamdlRateLimitError:
                print(f"rate-limited on {cid}; retry {attempt}/4", file=sys.stderr)
                await asyncio.sleep(5 * attempt)
            except GamdlApiResponseError as e:
                status, http = f"error:{str(e)[:80]}", ""
                code = ""
                break
            except GamdlAuthenticationError as e:
                real = getattr(e, "status_code", "")
                log_row(
                    {
                        "catalog_id": cid,
                        "name": item["name"],
                        "album": item["album"],
                        "status": "abort",
                        "http": real,
                        "variant": variant,
                    }
                )
                print(
                    f"AUTH ERROR (HTTP {real}) on {item['name']} — aborting batch",
                    file=sys.stderr,
                )
                status, code = "abort", None
                break
        if code is None and status == "abort":
            break
        if code is None:
            status, http, code = "rate-limited", 429, ""
            log_row(
                {
                    "catalog_id": cid,
                    "name": item["name"],
                    "album": item["album"],
                    "status": status,
                    "http": http,
                    "variant": variant,
                }
            )
            done += 1
            continue
        log_row(
            {
                "catalog_id": cid,
                "name": item["name"],
                "album": item["album"],
                "status": status,
                "http": code,
                "variant": variant,
            }
        )
        done += 1
        print(f"[{status}] {item['album']} — {item['name']}", file=sys.stderr, flush=True)
        await asyncio.sleep(1.05)
        if n % 20 == 0:
            await asyncio.sleep(15)
    print(f"BATCH DONE: {done} attempted, {skipped} canary-skipped", flush=True)
    return 0


async def main_async(argv: list) -> int:
    args = normalize_args(argv)
    plan = load_plan()
    async with await session.open_api() as api:
        if args and args[0] == "canary":
            return await _run_canary(api, plan, args[1])
        # batch
        canary_id = args[1] if len(args) > 1 and args[0] == "batch" else None
        return await _run_batch(api, plan, canary_id)


def main(argv: list | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    return asyncio.run(main_async(argv))


if __name__ == "__main__":
    sys.exit(main())