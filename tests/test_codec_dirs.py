"""Codec-class directory routing: mapping, path formatting and download routing.

Covers ``--codec-dirs`` / ``output.codec_dirs``: songs land under a fixed
Lossless/Lossy/Atmos directory beneath the output root, chosen from the codec
actually delivered. Default behavior (flag off) must stay byte-for-byte.
"""

from __future__ import annotations

import shutil
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import yaml
from click.testing import CliRunner

from gamdl.cli.commands.runner import _formatter
from gamdl.cli.config.loader import ConfigError, click_default_map, load_config
from gamdl.cli.main import main
from gamdl.cli.options import RipOptions
from gamdl.download import (
    Downloader,
    MediaDatabase,
    PathFormatter,
    Tags,
)
from gamdl.download.paths import CODEC_CLASS_DIRS, codec_class_dir
from gamdl.media import (
    MusicVideo,
    MusicVideoCodec,
    Song,
    SongCodec,
)
from gamdl.media.music_video.stream import MusicVideoStreams

TEST_URL = "https://music.apple.com/us/song/test/123"


class CodecClassDirMappingTests(unittest.TestCase):
    def test_every_song_codec_has_a_library_class(self):
        expected = {
            SongCodec.ALAC: "Lossless",
            SongCodec.ALAC_LOSSLESS: "Lossless",
            SongCodec.ALAC_HIRES: "Lossless",
            SongCodec.ATMOS: "Atmos",
            SongCodec.AAC: "Lossy",
            SongCodec.AAC_HE: "Lossy",
            SongCodec.AAC_BINAURAL: "Lossy",
            SongCodec.AAC_DOWNMIX: "Lossy",
            SongCodec.AAC_HE_BINAURAL: "Lossy",
            SongCodec.AAC_HE_DOWNMIX: "Lossy",
            SongCodec.AAC_WEB: "Lossy",
            SongCodec.AAC_HE_WEB: "Lossy",
            SongCodec.AC3: "Lossy",
        }
        self.assertEqual(set(expected), set(SongCodec))
        for codec, name in expected.items():
            with self.subTest(codec=codec.value):
                self.assertEqual(codec_class_dir(codec), name)
                self.assertEqual(CODEC_CLASS_DIRS[codec], name)

    def test_string_values_and_unknown_codecs(self):
        self.assertEqual(codec_class_dir("alac-hires"), "Lossless")
        self.assertEqual(codec_class_dir("atmos"), "Atmos")
        self.assertEqual(codec_class_dir("aac-web"), "Lossy")
        self.assertIsNone(codec_class_dir(None))
        self.assertIsNone(codec_class_dir("not-a-codec"))
        self.assertIsNone(codec_class_dir(7))


class PathFormatterCodecDirTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "Music"
        self.song = Song.from_id("1", api=Mock())
        self.tags = Tags(
            title="Genesis",
            album="Dua Lipa",
            album_artist="Dua Lipa",
            track_number=1,
        )

    def test_disabled_formatter_is_byte_identical_with_or_without_codec(self):
        plain = PathFormatter(self.root)
        self.assertFalse(plain.codec_dirs)
        for codec in (None, SongCodec.AAC, SongCodec.ATMOS, SongCodec.ALAC_HIRES):
            with self.subTest(codec=codec):
                self.assertEqual(
                    plain.get_media_path(self.song, self.tags, extension=".m4a"),
                    plain.get_media_path(
                        self.song, self.tags, extension=".m4a", codec=codec
                    ),
                    self.root / "Dua Lipa/Dua Lipa/01 Genesis.m4a",
                )
        with self.assertRaises(ValueError):
            PathFormatter(self.root, codec_dirs="yes")

    def test_routed_paths_use_the_codec_class_directory(self):
        routed = PathFormatter(self.root, codec_dirs=True)
        for codec, name in (
            (SongCodec.ALAC, "Lossless"),
            (SongCodec.ALAC_LOSSLESS, "Lossless"),
            (SongCodec.ALAC_HIRES, "Lossless"),
            (SongCodec.ATMOS, "Atmos"),
            (SongCodec.AAC, "Lossy"),
            (SongCodec.AAC_HE_WEB, "Lossy"),
            (SongCodec.AC3, "Lossy"),
        ):
            with self.subTest(codec=codec.value):
                self.assertEqual(
                    routed.get_media_path(
                        self.song, self.tags, extension=".m4a", codec=codec
                    ),
                    self.root / name / "Dua Lipa/Dua Lipa/01 Genesis.m4a",
                )

    def test_unrouted_codecs_and_missing_codec_stay_at_the_root(self):
        routed = PathFormatter(self.root, codec_dirs=True)
        base = self.root / "Dua Lipa/Dua Lipa/01 Genesis.m4a"
        for codec in (None, "unrecognized-codec"):
            with self.subTest(codec=codec):
                self.assertEqual(
                    routed.get_media_path(
                        self.song, self.tags, extension=".m4a", codec=codec
                    ),
                    base,
                )

    def test_routing_applies_to_every_folder_template_and_not_playlists(self):
        routed = PathFormatter(self.root, codec_dirs=True)
        no_album = Tags(artist="Solo", title="Loose")
        self.assertEqual(
            routed.get_media_path(
                self.song, no_album, extension=".m4a", codec=SongCodec.AAC
            ),
            self.root / "Lossy/Solo/Unknown Album/Loose.m4a",
        )
        compilation = Tags(
            artist="Various",
            album="Hits",
            album_artist="Various",
            compilation=True,
            title="Track",
            track_number=2,
        )
        self.assertEqual(
            routed.get_media_path(
                self.song, compilation, extension=".m4a", codec=SongCodec.ATMOS
            ),
            self.root / "Atmos/Compilations/Hits/02 Track.m4a",
        )
        from gamdl.download import PlaylistTags

        self.assertEqual(
            routed.get_playlist_path(PlaylistTags(title="Favorites", artist="Me")),
            self.root / "Playlists/Me/Favorites.m3u8",
        )


class DownloaderCodecDirTests(unittest.IsolatedAsyncioTestCase):
    """Routing inside the real download flow with the network layer mocked."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name).resolve()
        self.root = self.directory / "Music"
        self.raw = b"fake-staged-media-bytes"

    def downloader(self, *, codec_dirs: bool = False, database=None):
        tag_resolver = Mock()
        tag_resolver.get_tags = AsyncMock(
            return_value=Tags(
                title="Sample Track",
                artist="Sample Artist",
                album="Sample Album",
                album_artist="Sample Artist",
                track_number=1,
            )
        )
        muxer = Mock()
        muxer.remux_file = Mock(
            side_effect=lambda source, destination: shutil.copyfile(source, destination)
        )
        muxer.mux_file = Mock(
            side_effect=lambda *, video, destination, **_kwargs: shutil.copyfile(
                video, destination
            )
        )
        downloader = Downloader(
            tag_resolver=tag_resolver,
            muxer=muxer,
            path_formatter=PathFormatter(self.root, codec_dirs=codec_dirs),
            database=database,
        )

        async def save(
            _media_id, _source, _track, destination, _callback, *, event_callback=None
        ):
            destination.write_bytes(self.raw)
            return "none"

        downloader._save_track = AsyncMock(side_effect=save)
        return downloader

    def catalog_song(self, codec: SongCodec):
        media = Song.from_id("111", api=Mock())
        media.get_stream = AsyncMock(return_value=Mock(codec=codec))
        media.get_cover = AsyncMock(return_value=None)
        return media

    async def test_priority_fallback_routes_by_the_delivered_codec(self):
        downloader = self.downloader(codec_dirs=True)
        song = self.catalog_song(SongCodec.AAC)
        result = await downloader.download(
            song,
            tag=False,
            codec_priority=[SongCodec.ATMOS, SongCodec.AAC],
        )
        self.assertEqual(
            result.path,
            self.root / "Lossy/Sample Artist/Sample Album/01 Sample Track.m4a",
        )
        # The early selection is reused: no second stream fetch for the file.
        song.get_stream.assert_awaited_once()

    async def test_exact_and_virtual_codecs_route_by_the_delivered_stream(self):
        for requested, delivered, name in (
            (SongCodec.ATMOS, SongCodec.ATMOS, "Atmos"),
            (SongCodec.ALAC, SongCodec.ALAC_HIRES, "Lossless"),
            (SongCodec.ALAC, SongCodec.ALAC_LOSSLESS, "Lossless"),
            (SongCodec.AAC, SongCodec.AAC, "Lossy"),
        ):
            with self.subTest(requested=requested.value, delivered=delivered.value):
                downloader = self.downloader(codec_dirs=True)
                song = self.catalog_song(delivered)
                result = await downloader.download(song, tag=False, codec=requested)
                self.assertEqual(
                    result.path,
                    self.root / name / "Sample Artist/Sample Album/01 Sample Track.m4a",
                )

    async def test_disabled_formatter_keeps_the_flat_layout(self):
        downloader = self.downloader(codec_dirs=False)
        song = self.catalog_song(SongCodec.ALAC_HIRES)
        result = await downloader.download(
            song, tag=False, codec_priority=[SongCodec.ALAC_HIRES, SongCodec.AAC]
        )
        self.assertEqual(
            result.path,
            self.root / "Sample Artist/Sample Album/01 Sample Track.m4a",
        )

    async def test_music_videos_are_never_routed(self):
        downloader = self.downloader(codec_dirs=True)
        media = MusicVideo.from_id("222", api=Mock())
        media.get_streams = AsyncMock(
            return_value=MusicVideoStreams(
                video=Mock(codec=MusicVideoCodec.H264),
                audio=Mock(codec=SongCodec.AAC),
            )
        )
        media.get_cover = AsyncMock(return_value=None)
        result = await downloader.download(media, tag=False)
        # Videos keep the normal templates: no codec-class directory.
        self.assertEqual(
            result.path,
            self.root / "Sample Artist/Sample Album/01 Sample Track.m4v",
        )

    async def test_uploaded_songs_stay_unrouted(self):
        api = Mock()
        api.get_webplayback = AsyncMock(
            return_value={
                "songList": [
                    {
                        "assets": [
                            {
                                "URL": "https://example.com/audio",
                                "metadata": {"fileExtension": "mp3"},
                            }
                        ]
                    }
                ]
            }
        )
        song = Song(
            "i.uploaded",
            api=api,
            is_library=True,
            metadata={"id": "i.uploaded", "relationships": {"catalog": {"data": []}}},
        )
        downloader = self.downloader(codec_dirs=True)
        result = await downloader.download(song, tag=False)
        self.assertEqual(result.path.suffix, ".mp3")
        self.assertNotIn("Lossy", result.path.relative_to(self.root).parts)
        self.assertNotIn("Lossless", result.path.relative_to(self.root).parts)
        self.assertNotIn("Atmos", result.path.relative_to(self.root).parts)

    async def test_database_rows_stay_relative_under_the_codec_directory(self):
        database = MediaDatabase(self.directory / "media.sqlite3", root=self.root)
        downloader = self.downloader(codec_dirs=True, database=database)
        song = self.catalog_song(SongCodec.AAC)
        result = await downloader.download(song, tag=False, codec=SongCodec.AAC)
        relative = database.encode_path(result.path)
        self.assertEqual(
            relative, "Lossy/Sample Artist/Sample Album/01 Sample Track.m4a"
        )
        found = database.find_by_media_id(
            "songs", "111", root=self.root, extensions=(".m4a",), codec="aac"
        )
        self.assertIsNotNone(found)
        self.assertEqual(Path(found["path"]), result.path)


class CliCodecDirTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "config.yaml"

    def _write(self, text):
        self.path.write_text(text, encoding="utf-8")

    def test_help_lists_the_option(self):
        help_text = CliRunner().invoke(main, ["--no-config", "rip", "--help"]).output
        self.assertIn("--codec-dirs", help_text)
        self.assertIn("Lossless/Lossy/Atmos", help_text)

    def test_yaml_flag_reaches_rip_library_and_search_options(self):
        self._write("output:\n  codec_dirs: true\n")
        self.assertTrue(load_config(self.path).output.codec_dirs)
        self.assertTrue(click_default_map(load_config(self.path))["codec_dirs"])
        captured = []

        async def fake_run(options):
            captured.append(options)
            return 0

        with (
            patch("gamdl.cli.commands.runner.run_rip", side_effect=fake_run),
            patch("gamdl.cli.commands.library.require_terminal"),
            patch("gamdl.cli.commands.search.require_terminal"),
        ):
            runner = CliRunner()
            for command in (["rip", TEST_URL], ["library"], ["search", "music"]):
                with self.subTest(command=command):
                    result = runner.invoke(main, ["--config", str(self.path), *command])
                    self.assertEqual(result.exit_code, 0, result.output)
                    self.assertTrue(captured[-1].codec_dirs)
                    override = runner.invoke(
                        main,
                        ["--config", str(self.path), *command, "--no-codec-dirs"],
                    )
                    self.assertEqual(override.exit_code, 0, override.output)
                    self.assertFalse(captured[-1].codec_dirs)

    def test_invalid_yaml_is_rejected_without_rewrite(self):
        for value in ("yes-string", "1", "null", "[]"):
            with self.subTest(value=value):
                text = f"output:\n  codec_dirs: {value}\n"
                self._write(text)
                with self.assertRaisesRegex(
                    ConfigError, "output.codec_dirs must be a boolean"
                ):
                    load_config(self.path)
                self.assertEqual(self.path.read_text(), text)

    def test_generated_config_exposes_the_setting_as_false(self):
        generated = CliRunner().invoke(
            main, ["--config", str(self.path), "config", "init"]
        )
        self.assertEqual(generated.exit_code, 0, generated.output)
        config = yaml.safe_load(self.path.read_text())
        self.assertIs(config["output"]["codec_dirs"], False)

    def test_runner_formatter_receives_the_option(self):
        options = RipOptions(output_dir=str(self.path.parent), codec_dirs=True)
        self.assertTrue(_formatter(options).codec_dirs)
        default = replace(options, codec_dirs=False)
        self.assertFalse(_formatter(default).codec_dirs)


if __name__ == "__main__":
    unittest.main()
