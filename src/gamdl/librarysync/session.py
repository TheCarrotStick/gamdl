"""Shared Apple Music API session helper for the library-sync tools.

All tools authenticate through the same Apple Music state file and use the
same storefront language.  Defaults match the layout of the gamdl container
image (see ``docker/scripts/gamdl-daily.sh``: ``/config/.gamdl``,
``/artifacts``, ``/tools``, ``/music``) and can be overridden with
environment variables so the tools also work outside the container.

Recommended shim replacement for scripts that hardcoded these paths:
``python -m gamdl.librarysync.<tool>`` (see each module's docstring).
"""

from __future__ import annotations

import os
from pathlib import Path

DEFAULT_LANGUAGE = "en-US"

# Environment overrides (read at call time, not import time).
ENV_AUTH = "LIBRARYSYNC_AUTH"
ENV_CONFIG_DIR = "LIBRARYSYNC_CONFIG_DIR"
ENV_ARTIFACTS = "LIBRARYSYNC_ARTIFACTS"
ENV_TOOLS = "LIBRARYSYNC_TOOLS"
ENV_MUSIC = "LIBRARYSYNC_MUSIC"
ENV_MUSIC_ROOT = "LIBRARYSYNC_MUSIC_ROOT"


def _env_path(name: str, default: str) -> Path:
    return Path(os.environ.get(name) or default)


def auth_path() -> Path:
    """Apple Music auth state file (default: container ``/config/.gamdl``)."""
    return _env_path(ENV_AUTH, "/config/.gamdl/apple-auth.json")


def config_dir() -> Path:
    """gamdl config dir (auth file + media.sqlite3 live here)."""
    return _env_path(ENV_CONFIG_DIR, "/config/.gamdl")


def artifacts_dir() -> Path:
    """Writable scratch/artifacts dir (container mount ``/artifacts``)."""
    return _env_path(ENV_ARTIFACTS, "/artifacts")


def tools_dir() -> Path:
    """Read-only tool dir (container mount ``/tools``)."""
    return _env_path(ENV_TOOLS, "/tools")


def music_dir() -> Path:
    """Music mount root (container mount ``/music``)."""
    return _env_path(ENV_MUSIC, "/music")


def music_root() -> Path:
    """Host-side media root used by the offline hygiene tools."""
    return _env_path(ENV_MUSIC_ROOT, "/mnt/strm/Media/Music")


async def open_api(auth: str | Path | None = None, language: str = DEFAULT_LANGUAGE):
    """Open an authenticated :class:`AppleMusicApi` session.

    The API client import is lazy: it pulls in the native ``apple_auth``
    vendor package, which must not be required for unit tests of the pure
    logic in this package.
    """
    from gamdl.api.apple_music.client import AppleMusicApi

    return await AppleMusicApi.from_apple_auth(
        auth if auth is not None else auth_path(), language=language
    )