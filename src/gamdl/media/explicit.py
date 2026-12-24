"""Explicit-first registration preference for catalog songs.

Apple's catalog frequently registers the same recording twice: a censored
(clean) registration and an explicit twin, each with its own catalog IDs
(for example an album registered clean and again explicit, with per-track
clean/explicit twins underneath). Ripping a clean registration delivers
censored audio even when the owner prefers explicit content everywhere.

This module resolves the explicit twin of a clean song registration so the
rip pipeline can swap the download unit before any media bytes are fetched.

Every lookup is best-effort and rate-aware:

* only registrations whose ``contentRating`` is ``'clean'`` are probed;
* search, ISRC and album-track responses are cached per run;
* library records that omit the rating are matched through their catalog
  registration, with one cached catalog fetch per catalog ID;
* any API failure keeps the original registration instead of failing a rip.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from .enums import SelectionKind
from .exceptions import GamdlMediaError
from .song import Song

if TYPE_CHECKING:
    from gamdl.api import AppleMusicApi

    from .base import Media


_QUERY_NOISE_PATTERN = re.compile(r"[(\[][^)\]]*[)\]]")
_ISRC_PATTERN = re.compile(r"[A-Z]{2}[A-Z0-9]{3}[0-9]{7}")
# Apple stylizes names with typographic dashes and quotes (JAŸ-Z vs JAY-Z);
# fold them to ASCII so twin matching is insensitive to the variant.
_FOLD_TRANSLATION = {
    **{code: "-" for code in range(0x2010, 0x2016)},
    0x2212: "-",
    0x2018: "'",
    0x2019: "'",
    0x02BC: "'",
}

# Bound sibling-album tracklist fetches per album name: a same-name album
# search may return covers, deluxe variants and reissues beyond the twin.
_MAX_SIBLING_ALBUMS = 5

_UNDECIDED = object()


def _normalize_name(value: Any) -> str:
    """Case/space-insensitive comparison key for titles, artists and albums.

    Diacritics fold (NFKD) so stylized registrations compare equal, matching
    the loose-identity idiom used for library catalog matching.
    """
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.translate(_FOLD_TRANSLATION)
    return " ".join(text.casefold().split())


def _attributes(resource: Any) -> dict[str, Any]:
    attrs = resource.get("attributes") if isinstance(resource, dict) else None
    return attrs if isinstance(attrs, dict) else {}


def is_explicit_twin(
    clean_attributes: dict[str, Any],
    candidate: Any,
    *,
    exclude_ids: frozenset[str] = frozenset(),
) -> bool:
    """Whether a catalog resource is the explicit twin of a clean registration.

    Requires ``contentRating == 'explicit'`` and a matching song identity:
    the candidate must meet every piece of identity evidence the clean
    registration carries (title, artist, album — normalized case/space
    insensitive; checks the clean side cannot make are skipped). A
    candidate that cannot confirm the clean registration's evidence is
    not a twin: a mis-swap is worse than keeping the clean registration.
    """
    if not isinstance(candidate, dict) or candidate.get("type") not in {
        "songs",
        "song",
    }:
        return False
    candidate_id = candidate.get("id")
    if not isinstance(candidate_id, str) or not candidate_id:
        return False
    if candidate_id in exclude_ids:
        return False
    attrs = _attributes(candidate)
    if attrs.get("contentRating") != "explicit":
        return False
    clean_name = _normalize_name(clean_attributes.get("name"))
    if clean_name and clean_name != _normalize_name(attrs.get("name")):
        return False
    clean_artist = _normalize_name(clean_attributes.get("artistName"))
    if clean_artist and clean_artist != _normalize_name(attrs.get("artistName")):
        return False
    clean_album = _normalize_name(clean_attributes.get("albumName"))
    if clean_album and clean_album != _normalize_name(attrs.get("albumName")):
        return False
    return True


def select_explicit_twin(
    clean_attributes: dict[str, Any],
    candidates: Iterable[Any],
    *,
    exclude_ids: frozenset[str] = frozenset(),
) -> str | None:
    """Return the first candidate ID that is an explicit twin, else ``None``."""
    for candidate in candidates:
        if is_explicit_twin(clean_attributes, candidate, exclude_ids=exclude_ids):
            return candidate["id"]
    return None


class ExplicitTwinResolver:
    """Resolve explicit twins of clean song registrations, once per run.

    Everything except a ``clean`` registration is free: the rating rides on
    metadata the rip loop already fetched for display titles, and every
    catalog response this resolver does need is cached by search key, ISRC,
    album name or catalog ID.
    """

    def __init__(self, api: AppleMusicApi) -> None:
        self.api = api
        # Clean media ID -> twin ID (or ``None`` once decided).
        self._decided: dict[str, str | None] = {}
        self._searches: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self._isrc: dict[str, list[dict[str, Any]]] = {}
        self._catalog_records: dict[str, dict[str, Any] | None] = {}
        self._sibling_albums: dict[str, list[str]] = {}
        self._album_tracks: dict[str, list[dict[str, Any]]] = {}

    async def resolve(
        self, media: Media, metadata: dict[str, Any] | None
    ) -> str | None:
        """Return the explicit twin's catalog ID for a clean song registration.

        ``metadata`` is the registration record the caller already fetched
        (the rip loop resolves display titles from it). ``None`` means keep
        the original registration: it is not clean, no twin exists, or a
        lookup failed. This method never raises; twin preference must never
        fail a rip.
        """
        if not isinstance(media, Song):
            return None
        try:
            return await self._resolve(media, metadata)
        except Exception:  # noqa: BLE001 - best-effort by contract
            return None

    async def _resolve(
        self, media: Song, metadata: dict[str, Any] | None
    ) -> str | None:
        decided = self._decided.get(media.id, _UNDECIDED)
        if decided is not _UNDECIDED:
            return decided
        attrs = _attributes(metadata)
        rating = attrs.get("contentRating")
        if media.is_library and rating is None:
            # Library records can omit the rating; their catalog
            # registration carries it plus the full matching attributes.
            # One cached fetch per catalog ID, only for unrated records.
            catalog_attrs = await self._library_catalog_attributes(
                media, attrs
            )
            if catalog_attrs is not None:
                attrs = catalog_attrs
                rating = catalog_attrs.get("contentRating")
        if rating != "clean":
            # Only clean registrations are probed; explicit or unrated
            # registrations keep their download unit untouched.
            return None
        twin = await self._find_twin(media, attrs)
        self._decided[media.id] = twin
        return twin

    async def _library_catalog_attributes(
        self, media: Song, library_attrs: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Catalog attributes for a library registration, best-effort."""
        catalog_id: str | None = None
        play_params = library_attrs.get("playParams")
        if isinstance(play_params, dict):
            value = play_params.get("catalogId")
            if isinstance(value, str) and value:
                catalog_id = value
        if catalog_id is None:
            try:
                catalog_id = await media._catalog_id()
            except GamdlMediaError:
                # Unmatched personal-library uploads have no catalog
                # registration to prefer.
                return None
        if catalog_id is None:
            return None
        if catalog_id in self._catalog_records:
            return self._catalog_records[catalog_id]
        payload = await self.api.get_song(catalog_id)
        items = payload.get("data") if isinstance(payload, dict) else None
        attrs = None
        if isinstance(items, list) and items and isinstance(items[0], dict):
            attrs = _attributes(items[0]) or None
        self._catalog_records[catalog_id] = attrs
        return attrs

    async def _find_twin(
        self, media: Song, attrs: dict[str, Any]
    ) -> str | None:
        exclude = frozenset({media.id})
        # (a) ISRC match when the registration exposes one.
        isrc = attrs.get("isrc")
        if isinstance(isrc, str):
            isrc = isrc.strip().upper()
            if _ISRC_PATTERN.fullmatch(isrc):
                candidates = await self._songs_by_isrc(isrc)
                twin = select_explicit_twin(attrs, candidates, exclude_ids=exclude)
                if twin is not None:
                    return twin
        name = attrs.get("name")
        if not isinstance(name, str) or not name.strip():
            return None
        # (b) Title/artist catalog search.
        artist = attrs.get("artistName")
        candidates = await self._search_songs(name, artist)
        twin = select_explicit_twin(attrs, candidates, exclude_ids=exclude)
        if twin is not None:
            return twin
        # (c) Album-tracklist ripping: a sibling registration of the same
        #     album may carry the explicit track under a different album ID.
        return await self._sibling_album_twin(media, attrs)

    async def _search_songs(
        self, name: str, artist: Any
    ) -> list[dict[str, Any]]:
        key = (_normalize_name(name), _normalize_name(artist))
        if key not in self._searches:
            term = " ".join(_QUERY_NOISE_PATTERN.sub(" ", name).split())
            if isinstance(artist, str) and artist.strip():
                term = f"{term} {artist}".strip()
            self._searches[key] = await self._search_resources(term, "songs")
        return self._searches[key]

    async def _search_resources(
        self, term: str, resource_type: str
    ) -> list[dict[str, Any]]:
        response = await self.api.get_search_results(
            term, types=resource_type, limit=25
        )
        results = response.get("results") if isinstance(response, dict) else None
        group = results.get(resource_type) if isinstance(results, dict) else None
        data = group.get("data") if isinstance(group, dict) else None
        if not isinstance(data, list):
            return []
        return [item for item in data if isinstance(item, dict)]

    async def _songs_by_isrc(self, isrc: str) -> list[dict[str, Any]]:
        if isrc not in self._isrc:
            response = await self.api.get_songs_by_isrc(isrc)
            data = response.get("data") if isinstance(response, dict) else None
            self._isrc[isrc] = (
                [item for item in data if isinstance(item, dict)]
                if isinstance(data, list)
                else []
            )
        return self._isrc[isrc]

    async def _sibling_album_twin(
        self, media: Song, attrs: dict[str, Any]
    ) -> str | None:
        source = media.source
        if source is None or source.kind != SelectionKind.ALBUM_TRACKS.value:
            return None
        album_name = attrs.get("albumName")
        if not isinstance(album_name, str) or not album_name.strip():
            return None
        name = _normalize_name(attrs.get("name"))
        if not name:
            return None
        artist = _normalize_name(attrs.get("artistName"))
        siblings = await self._sibling_album_ids(
            album_name, exclude_id=str(source.id), artist=artist
        )
        for album_id in siblings:
            for track in await self._album_track_list(album_id):
                track_attrs = _attributes(track)
                track_id = track.get("id")
                if not isinstance(track_id, str) or not track_id:
                    continue
                if track_attrs.get("contentRating") != "explicit":
                    continue
                if _normalize_name(track_attrs.get("name")) != name:
                    continue
                track_artist = _normalize_name(track_attrs.get("artistName"))
                if artist and track_artist and track_artist != artist:
                    continue
                return track_id
        return None

    async def _sibling_album_ids(
        self, album_name: str, *, exclude_id: str, artist: str
    ) -> list[str]:
        key = _normalize_name(album_name)
        if key not in self._sibling_albums:
            term = " ".join(_QUERY_NOISE_PATTERN.sub(" ", album_name).split())
            hits = await self._search_resources(term, "albums")
            siblings: list[str] = []
            for hit in hits:
                hit_id = hit.get("id")
                hit_attrs = _attributes(hit)
                if (
                    hit.get("type") != "albums"
                    or not isinstance(hit_id, str)
                    or not hit_id
                    or hit_id == exclude_id
                ):
                    continue
                if _normalize_name(hit_attrs.get("name")) != key:
                    continue
                hit_artist = _normalize_name(hit_attrs.get("artistName"))
                if artist and hit_artist and hit_artist != artist:
                    continue
                if hit_id not in siblings:
                    siblings.append(hit_id)
                if len(siblings) >= _MAX_SIBLING_ALBUMS:
                    break
            self._sibling_albums[key] = siblings
        return self._sibling_albums[key]

    async def _album_track_list(
        self, album_id: str
    ) -> list[dict[str, Any]]:
        if album_id not in self._album_tracks:
            tracks: list[dict[str, Any]] = []
            async for track in self.api.iter_album_tracks(album_id):
                if isinstance(track, dict):
                    tracks.append(track)
            self._album_tracks[album_id] = tracks
        return self._album_tracks[album_id]