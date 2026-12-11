"""Lazy song operations layered on the existing Apple Music API."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from typing import Any

import httpx

from gamdl.api.exceptions import GamdlApiResponseError

from ...exceptions import GamdlError
from ..base import Media
from ..exceptions import GamdlMediaError, StreamNotAvailableError
from ..stream import AudioStream, HttpStream
from .enums import SongCodec
from .lyrics import Lyrics
from .models import StreamSelector
from .stream import SongStreamResolver

_ISRC_PATTERN = re.compile(r"[A-Z]{2}[A-Z0-9]{3}[0-9]{7}")
_TOKEN_PATTERN = re.compile(r"[^\W_]+", re.UNICODE)
_QUERY_NOISE_PATTERN = re.compile(r"[(\[][^)\]]*[)\]]")


def _match_tokens(value: Any) -> frozenset[str]:
    """Unicode-normalized word tokens for loose title/artist comparison.

    Catalog records and library deliveries differ in stylization (``JAŸ-Z``
    vs ``JAY-Z``), featured-artist ordering, and punctuation, so identity
    checks compare token sets instead of raw strings.
    """
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return frozenset(token.casefold() for token in _TOKEN_PATTERN.findall(text))


def _album_score(library_album: Any, candidate_album: Any) -> float:
    """Reward album titles that match or contain the library album wording."""
    library_tokens = _match_tokens(library_album)
    candidate_tokens = _match_tokens(candidate_album)
    if not library_tokens or not candidate_tokens:
        return 0.0
    if library_tokens == candidate_tokens:
        return 3.0
    overlap = len(library_tokens & candidate_tokens)
    if not overlap:
        return 0.0
    if candidate_tokens <= library_tokens or library_tokens <= candidate_tokens:
        return 2.0 + overlap / max(len(library_tokens), len(candidate_tokens))
    return 0.9 * overlap / min(len(library_tokens), len(candidate_tokens))


def _duration_score(library_duration: Any, candidate_duration: Any) -> float:
    """Score duration proximity; anything beyond ten seconds scores zero."""
    if not isinstance(library_duration, int) or not isinstance(candidate_duration, int):
        return 0.0
    difference = abs(library_duration - candidate_duration)
    if difference <= 1000:
        return 2.0
    if difference <= 3000:
        return 1.5
    if difference <= 10000:
        return 0.5
    return 0.0


def _select_catalog_match(attributes: dict, candidates: Sequence[Any]) -> str | None:
    """Pick the best catalog candidate for library song attributes.

    Title and artist token sets must match exactly; album wording and
    duration then rank the remaining candidates. Candidates sharing no
    album evidence and no near duration are rejected, and ties keep the
    first candidate Apple returned.
    """
    name = _match_tokens(attributes.get("name"))
    artist = _match_tokens(attributes.get("artistName"))
    if not name or not artist:
        return None
    best_id: str | None = None
    best_score = 0.0
    for item in candidates:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            continue
        candidate = item.get("attributes")
        candidate = candidate if isinstance(candidate, dict) else {}
        if _match_tokens(candidate.get("name")) != name:
            continue
        if _match_tokens(candidate.get("artistName")) != artist:
            continue
        score = _album_score(attributes.get("albumName"), candidate.get("albumName"))
        score += _duration_score(
            attributes.get("durationInMillis"), candidate.get("durationInMillis")
        )
        if score <= 0.0 or score <= best_score:
            continue
        best_id = item["id"]
        best_score = score
    return best_id


class Song(Media):
    """An Apple Music song; every network-dependent operation is explicit.

    Cover metadata comes from the catalog resource; playback metadata is
    available independently for downstream tag resolution. Neither lyrics nor
    streaming assets are requested just because the song object was created.
    """

    resource_type = "songs"
    library_type = "library-songs"

    async def is_uploaded(self) -> bool:
        """Whether a personal-library song has no catalog counterpart."""
        if not self.is_library:
            return False
        try:
            await self._catalog_id()
        except GamdlMediaError:
            return True
        return False

    async def _unmatched_library_catalog_id(self) -> str | None:
        """Match an unmatched library song to a streamable catalog resource.

        Apple delivers some personal-library songs (typically owned
        purchases) as DRM'd iTunes-style streams whose library record lacks
        a catalog relationship. Their webplayback assets still carry the
        recording's ISRC, and the title/artist usually find the catalog
        copy even when Apple filed the delivery under a stale or variant
        ISRC. A confident title/artist/album/duration match lets playback
        use the normal catalog pipeline and the configured codec
        preferences instead of the direct-upload path, which cannot
        decrypt these deliveries.
        """
        attributes = (await self.get_metadata()).get("attributes") or {}
        if not (attributes.get("name") or attributes.get("artistName")):
            # Nothing to match on: skip the webplayback/search attempts
            # entirely (callers such as lyrics-availability checks must not
            # trigger network work for metadata-less records).
            return None
        isrc = await self._asset_isrc()
        if isrc is not None:
            response = await self.api.get_songs_by_isrc(isrc)
            candidates = response.get("data") if isinstance(response, dict) else None
            match = _select_catalog_match(attributes, candidates or [])
            if match is not None:
                return match
        return await self._search_catalog_match(attributes)

    async def _search_catalog_match(self, attributes: dict) -> str | None:
        """Best-effort catalog match by title/artist search when ISRC fails."""
        name = _QUERY_NOISE_PATTERN.sub(" ", str(attributes.get("name") or ""))
        term = f"{attributes.get('artistName') or ''} {name}".strip()
        if not term:
            return None
        try:
            response = await self.api.get_search_results(term, types="songs", limit=25)
        except GamdlError:
            return None
        results = response.get("results") if isinstance(response, dict) else None
        songs = results.get("songs") if isinstance(results, dict) else None
        candidates = songs.get("data") if isinstance(songs, dict) else None
        return _select_catalog_match(attributes, candidates or [])

    async def _asset_isrc(self) -> str | None:
        """Read the ISRC carried by this song's library webplayback assets."""
        try:
            payload = await self._get_webplayback()
        except GamdlError:
            return None
        songs = payload.get("songList") if isinstance(payload, dict) else None
        for entry in songs or []:
            if not isinstance(entry, dict):
                continue
            for asset in entry.get("assets") or []:
                if not isinstance(asset, dict):
                    continue
                metadata = asset.get("metadata")
                xid = metadata.get("xid") if isinstance(metadata, dict) else None
                if not isinstance(xid, str) or "isrc:" not in xid:
                    continue
                isrc = xid.rsplit("isrc:", 1)[-1].strip().upper()
                if _ISRC_PATTERN.fullmatch(isrc):
                    return isrc
        return None

    async def get_uploaded_stream(self) -> tuple[HttpStream, str]:
        """Get the sole direct webplayback file for an unmatched library song."""
        if not await self.is_uploaded():
            raise StreamNotAvailableError("Song is not an unmatched library upload")

        async def load() -> tuple[HttpStream, str]:
            payload = await self._get_webplayback()
            songs = payload.get("songList") or []
            assets = songs[0].get("assets") or [] if songs else []
            if len(assets) != 1 or not isinstance(assets[0], dict):
                raise StreamNotAvailableError(
                    "Uploaded song has no single direct asset"
                )
            asset = assets[0]
            url = asset.get("URL")
            extension = (asset.get("metadata") or {}).get("fileExtension")
            if not isinstance(url, str) or not url.startswith("https://"):
                raise StreamNotAvailableError("Uploaded song has no HTTPS asset")
            if not isinstance(extension, str) or extension.lower() not in {
                "mp3",
                "m4a",
                "mp4",
                "aac",
            }:
                raise StreamNotAvailableError("Unsupported uploaded song format")
            return HttpStream(url, media_id=self.id), "." + extension.lower()

        return await self._load("uploaded_stream", load)

    async def get_streams(
        self,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> tuple[AudioStream | HttpStream, ...]:
        """Discover every source, including both assets profiles, without media bytes."""
        if await self.is_uploaded():
            stream, _ = await self.get_uploaded_stream()
            return (stream,)
        return await SongStreamResolver(self, client=client).get_streams()

    async def get_stream(
        self,
        *,
        codec: SongCodec | None = None,
        codec_priority: Sequence[SongCodec] | None = None,
        ask: bool = False,
        selector: StreamSelector | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> AudioStream | HttpStream:
        """Select a preferred codec, or interactively choose source and variant.

        With ``ask=True`` the selector receives a StreamSourceSelectionRequest
        followed by StreamSelectionRequest. Only the chosen source is fetched;
        codec preferences cannot override an interactive choice.
        """
        if await self.is_uploaded():
            stream, _ = await self.get_uploaded_stream()
            return stream
        return await SongStreamResolver(self, client=client).get_stream(
            codec=codec, codec_priority=codec_priority, ask=ask, selector=selector
        )

    async def _fetch_metadata(self) -> dict[str, Any]:
        payload = (
            await self.api.get_library_song(self.id)
            if self.is_library
            else await self.api.get_song(self.id)
        )
        items = payload.get("data")
        if not isinstance(items, list) or not items:
            raise GamdlMediaError("Apple Music returned no song metadata")
        return items[0]

    async def get_lyrics(
        self,
        *,
        syllable: bool = False,
        language: str | None = None,
        lyrics_language: str | None = None,
        script: str | None = None,
    ) -> Lyrics | None:
        """Fetch, parse and cache standard or syllable-timed TTML on demand.

        This returns ``None`` if the API returns no TTML resource; API failures
        still propagate. Locale and timing options have distinct cache keys.
        """
        key = ("lyrics", syllable, language, lyrics_language, script)

        async def load() -> Lyrics | None:
            # Interludes and instrumental tracks explicitly advertise that
            # lyrics do not exist. Apple returns HTTP 404 for their lyrics
            # endpoint, which must not fail an otherwise successful download.
            metadata = await self.get_metadata()
            if metadata.get("attributes", {}).get("hasLyrics") is False:
                return None
            catalog_id = await self._catalog_id()
            try:
                if syllable:
                    payload = await self.api.get_syllable_lyrics(
                        catalog_id,
                        language=language,
                        lyrics_language=lyrics_language,
                        script=script,
                        extend="ttmlLocalizations",
                    )
                else:
                    payload = await self.api.get_lyrics(catalog_id, language=language)
            except GamdlApiResponseError as exc:
                # Some catalog resources omit `hasLyrics`, while the endpoint
                # still returns 404 for unavailable lyrics. Do not suppress
                # authorization, rate limits, transport or other API errors.
                if exc.status_code != 404:
                    raise
                return None
            items = payload.get("data") or []
            if not items:
                return None
            attrs = items[0].get("attributes", {})
            raw = attrs.get("ttml")
            if not isinstance(raw, str):
                localizations = attrs.get("ttmlLocalizations")
                if isinstance(localizations, str):
                    raw = localizations
                elif isinstance(localizations, dict):
                    raw = next(
                        (v for v in localizations.values() if isinstance(v, str)), None
                    )
            if not isinstance(raw, str) or not raw:
                return None
            return Lyrics.from_ttml(raw, syllable=syllable)

        return await self._load(key, load)

    async def _get_assets(
        self,
        *,
        include_license_urls: bool = True,
        hls_encryption: str = "CBC",
        hls_profile: str = "enhancedHls",
    ) -> dict[str, Any]:
        """Internal: fetch song asset metadata without downloading media.

        Asset preferences are part of the cache key. The stream/decryption
        abstraction is a later milestone; this returns raw asset metadata.
        """
        key = ("assets", include_license_urls, hls_encryption, hls_profile)

        async def load() -> dict[str, Any]:
            return await self.api.get_assets(
                await self._catalog_id(),
                kind="song",
                include_license_urls=include_license_urls,
                hls_encryption=hls_encryption,
                hls_profile=hls_profile,
            )

        return await self._load(key, load)

    async def _get_webplayback(self) -> dict[str, Any]:
        """Internal: lazily cache web playback for tagging and future streams."""
        return await self._load(
            "webplayback",
            lambda: self.api.get_webplayback(self.id, is_library=self.is_library),
        )

    async def _get_store_playback(self) -> dict[str, Any]:
        """Share direct Store playback between stream and tag consumers."""
        return await self._load(
            "store_playback", lambda: self.api.get_playback(self.id)
        )
