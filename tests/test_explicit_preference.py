"""Offline tests for explicit-twin preference of clean song registrations."""

from __future__ import annotations

import asyncio
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from gamdl.cli.commands.runner import run_rip
from gamdl.cli.options import RipOptions
from gamdl.download import DownloadResult, MediaStatus
from gamdl.media import (
    CoverCache,
    MediaSource,
    MusicVideo,
    ExplicitTwinResolver,
    Song,
)
from gamdl.media.explicit import (
    is_explicit_twin,
    select_explicit_twin,
    _normalize_name,
)

CLEAN_ALBUM = "Watch the Throne"
EXPLICIT_ALBUM = "Watch the Throne"


def song_record(
    record_id: str,
    name: str = "Ni**as in Paris",
    artist: str = "JAY-Z",
    album: str | None = CLEAN_ALBUM,
    rating: str | None = "clean",
    **extra,
) -> dict:
    attributes = {
        "name": name,
        "artistName": artist,
        "albumName": album,
        "contentRating": rating,
        **extra,
    }
    return {"id": record_id, "type": "songs", "attributes": attributes}


def album_hit(
    album_id: str,
    name: str = CLEAN_ALBUM,
    artist: str = "JAY-Z",
    rating: str = "explicit",
) -> dict:
    return {
        "id": album_id,
        "type": "albums",
        "attributes": {"name": name, "artistName": artist, "contentRating": rating},
    }


def search_response(group: str, data: list[dict]) -> dict:
    return {"results": {group: {"data": data}}}


def clean_song(api, record: dict, source: MediaSource | None = None) -> Song:
    is_library = str(record.get("type", "")).startswith("library-")
    song = Song(record["id"], api=api, is_library=is_library, metadata=record)
    song.source = source
    return song


class NormalizeNameTests(unittest.TestCase):
    def test_folds_case_spaces_and_stylization(self):
        self.assertEqual(_normalize_name("  JAY-Z  "), "jay-z")
        self.assertEqual(_normalize_name("JAY\u2011Z"), _normalize_name("JAY-Z"))
        self.assertEqual(_normalize_name("JA\u0178-Z"), "jay-z")
        self.assertEqual(
            _normalize_name("Don\u2019t Stop"), _normalize_name("Don't Stop")
        )
        self.assertEqual(_normalize_name(None), "")
        self.assertEqual(_normalize_name("  a   b "), "a b")


class IsExplicitTwinTests(unittest.TestCase):
    def setUp(self):
        self.clean = song_record("1440766431", rating="clean")["attributes"]

    def test_accepts_matching_explicit_registration(self):
        twin = song_record("1440845524", rating="explicit")
        self.assertTrue(is_explicit_twin(self.clean, twin))

    def test_rejects_contradicting_evidence(self):
        cases = {
            "clean candidate": song_record("2", rating="clean"),
            "unrated candidate": song_record("3", rating=None),
            "other artist": song_record("4", artist="Kanye West", rating="explicit"),
            "other album": song_record(
                "5", album="Some Other Album", rating="explicit"
            ),
            "other title": song_record("6", name="Otis", rating="explicit"),
            "music video": {
                "id": "7",
                "type": "music-videos",
                "attributes": {"name": "Ni**as in Paris", "contentRating": "explicit"},
            },
            "missing id": {
                "type": "songs",
                "attributes": {"name": "Ni**as in Paris", "contentRating": "explicit"},
            },
        }
        for label, candidate in cases.items():
            with self.subTest(label=label):
                self.assertFalse(is_explicit_twin(self.clean, candidate))

    def test_rejects_excluded_id(self):
        twin = song_record("1440845524", rating="explicit")
        self.assertFalse(
            is_explicit_twin(self.clean, twin, exclude_ids=frozenset({"1440845524"}))
        )

    def test_clean_side_evidence_governs_matching(self):
        # A clean registration without album evidence accepts a twin that
        # carries one; the checks it cannot make are skipped.
        clean_no_album = dict(self.clean, albumName=None)
        twin = song_record("9", rating="explicit")
        self.assertTrue(is_explicit_twin(clean_no_album, twin))
        # Conversely, evidence the clean side carries must be met: a hit
        # without artistName cannot confirm the twin and is rejected.
        bare = song_record("8", rating="explicit")["attributes"]
        bare.pop("artistName")
        self.assertFalse(is_explicit_twin(self.clean, bare))
        # A candidate album mismatch rejects even with matching title/artist.
        other_album = song_record("15", album="Other Album", rating="explicit")
        self.assertFalse(is_explicit_twin(self.clean, other_album))

    def test_select_returns_first_match(self):
        candidates = [
            song_record("10", rating="clean"),
            song_record("11", artist="Other", rating="explicit"),
            song_record("12", rating="explicit"),
            song_record("13", rating="explicit"),
        ]
        self.assertEqual(
            select_explicit_twin(self.clean, candidates),
            "12",
        )
        self.assertIsNone(
            select_explicit_twin(self.clean, [song_record("14", rating="clean")])
        )


class ExplicitTwinResolverTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.api = Mock()
        self.api.get_search_results = AsyncMock(
            return_value=search_response("songs", [])
        )
        self.api.get_songs_by_isrc = AsyncMock(return_value={"data": []})
        self.api.get_song = AsyncMock(return_value={"data": []})
        self.resolver = ExplicitTwinResolver(self.api)

    async def test_explicit_registration_is_not_probed(self):
        song = clean_song(
            self.api, song_record("1", rating="explicit")
        )
        self.assertIsNone(await self.resolver.resolve(song, await song.get_metadata()))
        self.api.get_search_results.assert_not_awaited()
        self.api.get_songs_by_isrc.assert_not_awaited()
        self.api.get_song.assert_not_awaited()

    async def test_unrated_catalog_registration_is_not_probed(self):
        song = clean_song(self.api, song_record("1", rating=None))
        self.assertIsNone(await self.resolver.resolve(song, await song.get_metadata()))
        self.api.get_search_results.assert_not_awaited()

    async def test_clean_registration_without_twin_keeps_original(self):
        self.api.get_search_results = AsyncMock(
            return_value=search_response(
                "songs",
                [
                    song_record("1440766431", rating="clean"),
                    song_record("20", artist="Kanye West", rating="explicit"),
                    song_record("21", album="Other Album", rating="explicit"),
                ],
            )
        )
        song = clean_song(self.api, song_record("1440766431"))
        self.assertIsNone(await self.resolver.resolve(song, await song.get_metadata()))

    async def test_search_twin_uses_title_artist_term(self):
        self.api.get_search_results = AsyncMock(
            return_value=search_response(
                "songs",
                [
                    song_record("1440766431", rating="clean"),
                    song_record("1440845524", rating="explicit"),
                ],
            )
        )
        song = clean_song(self.api, song_record("1440766431"))
        self.assertEqual(
            await self.resolver.resolve(song, await song.get_metadata()),
            "1440845524",
        )
        term = self.api.get_search_results.await_args.args[0]
        self.assertEqual(term, "Ni**as in Paris JAY-Z")
        self.assertEqual(
            self.api.get_search_results.await_args.kwargs["types"], "songs"
        )

    async def test_isrc_twin_preferred_over_search(self):
        self.api.get_songs_by_isrc = AsyncMock(
            return_value={
                "data": [
                    song_record("1440766431", rating="clean"),
                    song_record("1440845524", rating="explicit"),
                ]
            }
        )
        record = song_record("1440766431", isrc="USUM71114096")
        song = clean_song(self.api, record)
        self.assertEqual(
            await self.resolver.resolve(song, await song.get_metadata()),
            "1440845524",
        )
        self.api.get_songs_by_isrc.assert_awaited_once_with("USUM71114096")
        self.api.get_search_results.assert_not_awaited()

    async def test_isrc_without_twin_falls_through_to_search(self):
        self.api.get_search_results = AsyncMock(
            return_value=search_response(
                "songs", [song_record("1440845524", rating="explicit")]
            )
        )
        record = song_record("1440766431", isrc="USUM71114096")
        song = clean_song(self.api, record)
        self.assertEqual(
            await self.resolver.resolve(song, await song.get_metadata()),
            "1440845524",
        )
        self.api.get_search_results.assert_awaited_once()

    async def test_invalid_isrc_is_ignored(self):
        self.api.get_search_results = AsyncMock(
            return_value=search_response(
                "songs", [song_record("1440845524", rating="explicit")]
            )
        )
        record = song_record("1440766431", isrc="not-an-isrc")
        song = clean_song(self.api, record)
        self.assertEqual(
            await self.resolver.resolve(song, await song.get_metadata()),
            "1440845524",
        )
        self.api.get_songs_by_isrc.assert_not_awaited()

    async def test_sibling_album_twin_for_album_tracklists(self):
        async def album_tracks(album_id, *, is_library=False, limit=100):
            if album_id == "1440845249":
                yield song_record("1440766431", rating="clean")
                yield song_record("1440845524", rating="explicit")
            else:
                yield song_record("99", name="Otis", rating="explicit")

        self.api.iter_album_tracks = Mock(
            side_effect=lambda album_id, **kwargs: album_tracks(album_id)
        )

        def search(term, *, types, limit, offset=0):
            if types == "albums":
                return search_response(
                    "albums",
                    [
                        album_hit("1440766278", rating="clean"),
                        album_hit("1440845249", rating="explicit"),
                    ],
                )
            return search_response("songs", [song_record("1440766431", rating="clean")])

        self.api.get_search_results = AsyncMock(side_effect=search)
        source = MediaSource("album_tracks", "1440766278", 3)
        song = clean_song(self.api, song_record("1440766431"), source=source)
        self.assertEqual(
            await self.resolver.resolve(song, await song.get_metadata()),
            "1440845524",
        )

    async def test_sibling_album_skips_other_artists(self):
        def search(term, *, types, limit, offset=0):
            if types == "albums":
                return search_response(
                    "albums", [album_hit("1440845249", artist="Kanye West")]
                )
            return search_response("songs", [])

        self.api.get_search_results = AsyncMock(side_effect=search)
        source = MediaSource("album_tracks", "1440766278", 3)
        song = clean_song(self.api, song_record("1440766431"), source=source)
        self.assertIsNone(await self.resolver.resolve(song, await song.get_metadata()))
        self.api.iter_album_tracks.assert_not_called()

    async def test_no_sibling_probe_for_playlist_sources(self):
        self.api.get_search_results = AsyncMock(
            return_value=search_response("songs", [])
        )
        source = MediaSource("playlist_tracks", "pl.u-1", 0)
        song = clean_song(self.api, song_record("1440766431"), source=source)
        self.assertIsNone(await self.resolver.resolve(song, await song.get_metadata()))
        calls = [
            call.kwargs.get("types")
            for call in self.api.get_search_results.await_args_list
        ]
        self.assertEqual(calls, ["songs"])

    async def test_library_record_without_rating_uses_catalog_registration(self):
        catalog = song_record("1440845524", rating="clean")
        self.api.get_song = AsyncMock(return_value={"data": [catalog]})
        self.api.get_search_results = AsyncMock(
            return_value=search_response(
                "songs", [song_record("1440845600", rating="explicit")]
            )
        )
        library_record = {
            "id": "i.123",
            "type": "library-songs",
            "attributes": {
                "name": "Ni**as in Paris",
                "artistName": "JAY-Z",
                "playParams": {"catalogId": "1440845524"},
            },
        }
        song = clean_song(self.api, library_record)
        self.assertEqual(
            await self.resolver.resolve(song, await song.get_metadata()),
            "1440845600",
        )
        self.api.get_song.assert_awaited_once_with("1440845524")

    async def test_library_catalog_rating_is_cached_per_catalog_id(self):
        self.api.get_song = AsyncMock(
            return_value={"data": [song_record("1", rating="clean")]}
        )
        self.api.get_search_results = AsyncMock(
            return_value=search_response("songs", [])
        )
        for index in range(3):
            record = {
                "id": f"i.{index}",
                "type": "library-songs",
                "attributes": {
                    "name": f"Song {index}",
                    "artistName": "Artist",
                    "playParams": {"catalogId": "1"},
                },
            }
            song = clean_song(self.api, record)
            metadata = await song.get_metadata()
            self.assertIsNone(await self.resolver.resolve(song, metadata))
        self.api.get_song.assert_awaited_once()

    async def test_library_explicit_rating_costs_no_lookups(self):
        record = {
            "id": "i.1",
            "type": "library-songs",
            "attributes": {
                "name": "Song",
                "contentRating": "explicit",
            },
        }
        song = clean_song(self.api, record)
        self.assertIsNone(await self.resolver.resolve(song, await song.get_metadata()))
        self.api.get_song.assert_not_awaited()
        self.api.get_search_results.assert_not_awaited()

    async def test_api_failure_keeps_original(self):
        self.api.get_search_results = AsyncMock(
            side_effect=RuntimeError("rate limited")
        )
        song = clean_song(self.api, song_record("1440766431"))
        self.assertIsNone(await self.resolver.resolve(song, await song.get_metadata()))

    async def test_duplicate_registrations_are_decided_once(self):
        self.api.get_search_results = AsyncMock(
            return_value=search_response(
                "songs", [song_record("1440845524", rating="explicit")]
            )
        )
        song = clean_song(self.api, song_record("1440766431"))
        first = await self.resolver.resolve(song, await song.get_metadata())
        second = await self.resolver.resolve(song, await song.get_metadata())
        self.assertEqual(first, "1440845524")
        self.assertEqual(second, "1440845524")
        self.api.get_search_results.assert_awaited_once()

    async def test_non_song_media_is_ignored(self):
        video = MusicVideo("299199411", api=self.api)
        self.assertIsNone(await self.resolver.resolve(video, None))
        self.api.get_search_results.assert_not_awaited()


class RipSwapIntegrationTests(unittest.IsolatedAsyncioTestCase):
    """The rip loop swaps the download unit and keeps source attribution."""

    async def _execute(self, *, prefer_explicit: bool):
        api = Mock(active_subscription=True, storefront="us")
        api.account_restrictions = None
        record = song_record("1440766431")
        clean = Song("1440766431", api=api)
        clean.get_metadata = AsyncMock(return_value=record)
        source = MediaSource("playlist_tracks", "pl.u-1", 0)
        clean.source = source
        api.get_search_results = AsyncMock(
            return_value=search_response(
                "songs", [song_record("1440845524", rating="explicit")]
            )
        )

        class Resolver:
            def __init__(self, api, **kwargs):
                self.cover_cache = CoverCache()

            async def from_url(self, url):
                yield clean

        received = []

        async def fake_download(media, **kwargs):
            received.append(media)
            return DownloadResult(
                media.id,
                Path(f"{media.id}.m4a"),
                MediaStatus.DOWNLOADED,
                1024,
                None,
            )

        fake_downloader = Mock()
        fake_downloader.download = AsyncMock(side_effect=fake_download)
        fake_downloader.itunes_api = None
        options = RipOptions(
            ("https://music.apple.com/us/playlist/x/pl.u-1",),
            output_dir="Test Music",
            no_progress=True,
            prefer_explicit=prefer_explicit,
        )
        with (
            patch(
                "gamdl.cli.commands.runner._authenticate",
                new_callable=AsyncMock,
                return_value=api,
            ),
            patch(
                "gamdl.cli.commands.runner.create_drm",
                new_callable=AsyncMock,
                return_value=Mock(),
            ),
            patch("gamdl.cli.commands.runner.Downloader", return_value=fake_downloader),
            patch("gamdl.cli.commands.runner.MediaResolver", Resolver),
        ):
            code = await run_rip(options)
        self.assertEqual(code, 0)
        self.assertEqual(len(received), 1)
        return received[0]

    async def test_clean_registration_is_swapped_for_explicit_twin(self):
        media = await self._execute(prefer_explicit=True)
        self.assertEqual(media.id, "1440845524")
        self.assertFalse(media.is_library)
        # Collection attribution survives the swap (playlist M3U, DB source).
        self.assertIsNotNone(media.source)
        self.assertEqual(media.source.kind, "playlist_tracks")
        self.assertEqual(media.source.id, "pl.u-1")
        self.assertEqual(media.source.index, 0)

    async def test_disabled_preference_keeps_clean_registration(self):
        media = await self._execute(prefer_explicit=False)
        self.assertEqual(media.id, "1440766431")


class CleanRegistrationTagTests(unittest.IsolatedAsyncioTestCase):
    """Playback asset flags must not mark a clean registration explicit."""

    async def _tags_for(self, rating: str | None):
        from gamdl.download import TagResolver

        record = song_record("1440766431", rating=rating)
        record["attributes"]["playParams"] = {"id": "1440766431", "kind": "song"}
        api = Mock(supports_store_playback=False)
        song = Song("1440766431", api=api, metadata=record)
        # The delivered asset still flags the master recording explicit.
        asset = {
            "kind": "song",
            "itemId": "1440766431",
            "itemName": "Ni**as in Paris",
            "artistName": "JAY-Z",
            "explicit": 1,
        }
        song._get_webplayback = AsyncMock(
            return_value={"songList": [{"assets": [{"metadata": asset}]}]}
        )
        return await TagResolver().get_tags(song)

    async def test_clean_registration_forces_non_explicit_tags(self):
        tags = await self._tags_for("clean")
        self.assertFalse(tags.explicit)
        self.assertEqual(tags.rating, 0)

    async def test_explicit_registration_keeps_asset_flag(self):
        tags = await self._tags_for("explicit")
        self.assertTrue(tags.explicit)
        self.assertEqual(tags.rating, 1)

    async def test_unrated_registration_keeps_asset_flag(self):
        tags = await self._tags_for(None)
        self.assertTrue(tags.explicit)
        self.assertEqual(tags.rating, 1)


if __name__ == "__main__":
    unittest.main()