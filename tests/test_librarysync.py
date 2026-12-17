"""Unit tests for the gamdl.librarysync package (pure logic only: no live
Apple API, no network — the API client import is lazy in every tool module).

Mirrors the standalone cloudtools scripts' behaviour:
  cloudtools/cloud_add.py        -> gamdl.librarysync.cloud_add
  cloudtools/cloud_delete.py     -> gamdl.librarysync.cloud_delete
  cloudtools/karaoke-sync.py     -> gamdl.librarysync.karaoke
  cloudtools/playlist_export.py  -> gamdl.librarysync.export
  cloudtools/cloud_songs_rich.py, album_tracks.py, check_gone.py
                                 -> gamdl.librarysync.inventory
  cloudtools/apm-search.py, apm-lyrics.py
                                 -> gamdl.librarysync.catalog_search
  cloudtools/none-lyrics-check.py -> gamdl.librarysync.lyrics_audit
  cloudtools/scope-audit.py, lyric-audit.py, sidecar-remove.py,
  cloudtools/timing-truth.py     -> gamdl.librarysync.hygiene
"""

import csv
import json
import os
import struct
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

from gamdl.librarysync import (
    catalog_search,
    cloud_add,
    cloud_delete,
    export,
    hygiene,
    inventory,
    karaoke,
    lyrics_audit,
)


class CloudAddPlanTests(unittest.TestCase):
    def test_normalize_args_accepts_dashes(self):
        self.assertEqual(cloud_add.normalize_args(["--canary", "i.1"]), ["canary", "i.1"])
        self.assertEqual(cloud_add.normalize_args(["batch", "i.1"]), ["batch", "i.1"])
        self.assertEqual(cloud_add.normalize_args([]), [])

    def test_find_plan_item(self):
        plan = [{"catalog_id": 123, "name": "Song", "album": "Album"}]
        item = cloud_add.find_plan_item(plan, "123")
        self.assertIsNotNone(item)
        self.assertEqual(item["name"], "Song")
        self.assertIsNone(cloud_add.find_plan_item(plan, "999"))

    def test_log_row_writes_header_once_and_rows(self):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "cloud-addition-log.csv"
            cloud_add.log_row({"catalog_id": "i.1", "name": "A", "album": "B",
                               "status": "ok", "http": 200, "variant": "cookie"}, log)
            cloud_add.log_row({"catalog_id": "i.2", "name": "C", "album": "D",
                               "status": "http-403", "http": 403, "variant": "cookie"}, log)
            with open(log, encoding="utf-8") as f:
                rows = list(csv.reader(f))
        self.assertEqual(rows[0], cloud_add.ADD_LOG_HEADER)
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[1][1:7], ["i.1", "A", "B", "ok", "200", "cookie"])
        self.assertEqual(rows[2][4:7], ["http-403", "403", "cookie"])

    def test_already_added_ids_only_ok_rows(self):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "log.csv"
            with open(log, "w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow(cloud_add.ADD_LOG_HEADER)
                w.writerow(["ts", "i.ok", "n", "a", "ok", "200", "cookie"])
                w.writerow(["ts", "i.bad", "n", "a", "http-500", "500", "cookie"])
            self.assertEqual(cloud_add.already_added_ids(log), {"i.ok"})

    def test_read_chosen_variant_default_and_file(self):
        with tempfile.TemporaryDirectory() as td:
            vf = Path(td) / "add-variant.txt"
            self.assertEqual(cloud_add.read_chosen_variant(vf), "cookie")
            vf.write_text("both\n", encoding="utf-8")
            self.assertEqual(cloud_add.read_chosen_variant(vf), "both")
            vf.write_text("  \n", encoding="utf-8")
            self.assertEqual(cloud_add.read_chosen_variant(vf), "cookie")

    def test_headers_for_variants(self):
        creds = SimpleNamespace(developer_token="DEV", media_user_token="MUT")
        h = cloud_add.headers_for(creds, "cookie")
        self.assertEqual(h["authorization"], "Bearer DEV")
        self.assertEqual(h["cookie"], "media-user-token=MUT")
        self.assertNotIn("Music-User-Token", h)
        h = cloud_add.headers_for(creds, "music-user-token")
        self.assertEqual(h["Music-User-Token"], "MUT")
        self.assertNotIn("cookie", h)
        h = cloud_add.headers_for(creds, "both")
        self.assertEqual(h["cookie"], "media-user-token=MUT")
        self.assertEqual(h["Music-User-Token"], "MUT")
        h = cloud_add.headers_for(creds, "none")
        self.assertEqual(h, {"authorization": "Bearer DEV", "origin": "https://music.apple.com"})


class CloudDeleteBatchTests(unittest.TestCase):
    def test_normalize_args_modes(self):
        self.assertEqual(cloud_delete.normalize_args(["canary", "i.1"]), ("canary", "i.1"))
        self.assertEqual(cloud_delete.normalize_args(["--canary", "i.1"]), ("canary", "i.1"))
        self.assertEqual(cloud_delete.normalize_args(["batch"]), ("batch", None))
        # HARD GUARD: never fall through to batch on unrecognized/missing mode
        self.assertEqual(cloud_delete.normalize_args([]), (None, None))
        self.assertEqual(cloud_delete.normalize_args(["i.123"]), (None, None))
        self.assertEqual(cloud_delete.normalize_args(["--frobnicate"]), (None, None))

    def test_load_and_validate_batch(self):
        items = [
            {"library_id": "i.1", "kind": "albums", "title": "T", "artist": "A",
             "class": "c", "reason": "r"},
            {"library_id": "i.2", "kind": "music-videos"},
        ]
        self.assertEqual(cloud_delete.validate_items(items), items)
        with self.assertRaises(ValueError):
            cloud_delete.validate_items([{"library_id": "i.1", "kind": "songsx"}])
        with self.assertRaises(ValueError):
            cloud_delete.validate_items([{"kind": "songs"}])
        with self.assertRaises(ValueError):
            cloud_delete.validate_items(["not-an-object"])

    def test_find_item(self):
        items = [{"library_id": "i.1", "kind": "songs"}]
        self.assertEqual(cloud_delete.find_item(items, "i.1"), items[0])
        self.assertIsNone(cloud_delete.find_item(items, "i.9"))

    def test_status_for_response(self):
        self.assertEqual(cloud_delete.status_for_response(200), ("ok", 200))
        self.assertEqual(cloud_delete.status_for_response(202), ("ok", 202))
        self.assertEqual(cloud_delete.status_for_response(204), ("ok", 204))
        self.assertEqual(cloud_delete.status_for_response(403), ("http-403", 403))

    def test_log_row_format(self):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "cloud-deletion-log.csv"
            cloud_delete.log_row({"kind": "albums", "library_id": "i.1", "title": "T",
                                  "artist": "A", "class": "c", "reason": "r",
                                  "status": "ok", "http": 200}, log)
            with open(log, encoding="utf-8") as f:
                rows = list(csv.reader(f))
        self.assertEqual(rows[0], cloud_delete.DELETE_LOG_HEADER)
        self.assertEqual(rows[1][1:9], ["albums", "i.1", "T", "A", "c", "r", "ok", "200"])


class KaraokeMappingTests(unittest.TestCase):
    def test_all_songs_collects_nested_dicts(self):
        o = {"a": [{"catalog_id": 1}, "skip"], "b": {"c": [{"catalog_id": 2}]}, "d": 3}
        found = karaoke.all_songs(o)
        self.assertEqual([x.get("catalog_id") for x in found], [1, 2])
        self.assertEqual(karaoke.all_songs("scalar"), [])

    def test_build_catalog_map_requires_track_number_and_first_wins(self):
        inv = {"data": [
            {"catalog_id": "c1", "track_number": 1, "library_id": "l1"},
            {"catalog_id": "c1", "track_number": 2, "library_id": "l-dup"},
            {"catalog_id": "c2", "track_number": None, "library_id": "l2"},
            {"catalog_id": None, "track_number": 1, "library_id": "l3"},
        ]}
        self.assertEqual(karaoke.build_catalog_map(inv), {"c1": "l1"})

    def test_plan_members_maps_and_reports_unmapped(self):
        songs = [
            {"catalog_id": "c1", "label": "Song 1"},
            {"catalog_id": "cX", "label": "Song X"},
            {"catalog_id": None, "rel": "path/to/file.flac"},
        ]
        cat2lib = {"c1": "l1"}
        lib_ids, unmapped = karaoke.plan_members(songs, cat2lib)
        self.assertEqual(lib_ids, ["l1"])
        self.assertEqual(unmapped, ["Song X", "path/to/file.flac"])

    def test_diff_members_adds_and_stale(self):
        adds, stale = karaoke.diff_members(["l1", "l2", "l3"], ["l2", "l9"])
        self.assertEqual(adds, ["l1", "l3"])
        self.assertEqual(stale, ["l9"])

    def test_render_m3u8_with_gid_replaces_and_inserts(self):
        text = "#EXTM3U\n#PLAYLIST:Karaoke\n#EXTINF:1,A - B\nx.m4a\n"
        out = karaoke.render_m3u8_with_gid(text, "p.NEW")
        self.assertIn("#Gamdl-APPLE-MUSIC-ID:p.NEW\n#EXTINF", out)
        # replacing an existing header keeps position
        text2 = "#EXTM3U\n#Gamdl-APPLE-MUSIC-ID:p.OLD\n#PLAYLIST:Karaoke\n"
        out2 = karaoke.render_m3u8_with_gid(text2, "p.NEW")
        self.assertEqual(out2.count("#Gamdl-APPLE-MUSIC-ID"), 1)
        self.assertIn("#Gamdl-APPLE-MUSIC-ID:p.NEW", out2)
        # no #PLAYLIST: line -> header inserted after the first line
        out3 = karaoke.render_m3u8_with_gid("#EXTM3U\nx.m4a\n", "p.NEW")
        self.assertTrue(out3.startswith("#EXTM3U\n#Gamdl-APPLE-MUSIC-ID:p.NEW\n"))

    def test_write_m3u8_header_updates_file_atomically(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "Karaoke.m3u8"
            p.write_text("#EXTM3U\n#PLAYLIST:Karaoke\n#Gamdl-APPLE-MUSIC-ID:p.OLD\n", encoding="utf-8")
            karaoke.write_m3u8_header("p.NEW", p)
            self.assertIn("#Gamdl-APPLE-MUSIC-ID:p.NEW", p.read_text(encoding="utf-8"))
            self.assertEqual([f for f in os.listdir(td) if f.endswith(".tmp")], [])
            # missing file: warn only, no crash
            karaoke.write_m3u8_header("p.X", Path(td) / "nope" / "Karaoke.m3u8")


class ExportTests(unittest.TestCase):
    def test_parse_export_headers(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "Karaoke.m3u8"
            p.write_text(
                "\ufeff#EXTM3U\n#PLAYLIST:Karaoke\n#Gamdl-APPLE-MUSIC-ID:pl.u-123\n"
                "#Gamdl-PLAYLIST-ARTIST:Various\n#EXTINF:1,A - B\nx.m4a\n",
                encoding="utf-8",
            )
            gid, title, artist = export.parse_export(p)
        self.assertEqual((gid, title, artist), ("pl.u-123", "Karaoke", "Various"))

    def test_body_json_variants(self):
        r = SimpleNamespace(json=lambda: b'{"a": 1}')
        self.assertEqual(export.body_json(r), {"a": 1})
        r = SimpleNamespace(data={"a": 2})
        self.assertEqual(export.body_json(r), {"a": 2})
        r = SimpleNamespace(json=lambda: '{"a": 3}')
        self.assertEqual(export.body_json(r), {"a": 3})
        self.assertIsNone(export.body_json(SimpleNamespace()))

    def test_build_cloud_index_keys_by_p_id_and_global_id(self):
        pls = [{"id": "p.1", "attributes": {"name": "Karaoke", "artistName": "V",
                                            "playParams": {"globalId": "pl.u-1"}}}]
        cloud = export.build_cloud_index(pls)
        self.assertEqual(set(cloud), {"p.1", "pl.u-1"})
        self.assertEqual(cloud["pl.u-1"]["pid"], "p.1")
        self.assertEqual(cloud["pl.u-1"]["name"], "Karaoke")

    def test_select_local_map_codec_priority(self):
        rows = [("t1", "Lossy/A/01 x.flac"), ("t1", "Lossless/A/01 x.flac"),
                ("t1", "Atmos/A/01 x.flac"), ("t2", "Odd/A/01 x.flac"),
                ("t2", "Lossy/A/02 y.flac")]
        local = export.select_local_map(rows)
        self.assertEqual(local["t1"], (0, "Lossless/A/01 x.flac"))
        self.assertEqual(local["t2"][0], export.TREE_PRIORITY["Lossy"])

    def test_build_export_lines_counts_and_format(self):
        with tempfile.TemporaryDirectory() as td:
            music = Path(td) / "music"
            pldir = music / "Playlists"
            pldir.mkdir(parents=True)
            local = {"c1": (0, "Lossless/Artist/Album/01 Song.flac")}
            attrs = [
                {"name": "Song", "artistName": "Artist", "durationInMillis": 213_400,
                 "playParams": {"catalogId": "c1"}},
                {"name": "NoLocal", "artistName": "Other", "durationInMillis": 1000,
                 "playParams": {"catalogId": "cX"}},
                {"name": "NoCatalog", "durationInMillis": 0},
            ]
            lines, written, unresolved = export.build_export_lines(
                "pl.u-9", "Karaoke", "Various", attrs, local, music, pldir
            )
        self.assertEqual(written, 1)
        self.assertEqual(unresolved, 2)
        self.assertEqual(lines[0], "#EXTM3U")
        self.assertEqual(lines[1], "#PLAYLIST:Karaoke")
        self.assertEqual(lines[2], "#Gamdl-APPLE-MUSIC-ID:pl.u-9")
        self.assertEqual(lines[3], "#Gamdl-PLAYLIST-ARTIST:Various")
        self.assertEqual(lines[4], "#EXTINF:213,Artist - Song")
        self.assertEqual(lines[5], os.path.join("..", "Lossless", "Artist", "Album", "01 Song.flac"))


class InventoryTests(unittest.TestCase):
    def test_cat_id(self):
        res = {"relationships": {"catalog": {"data": [{"id": "i.cat"}]}}}
        self.assertEqual(inventory.cat_id(res), "i.cat")
        self.assertIsNone(inventory.cat_id({"relationships": {"catalog": {"data": []}}}))
        self.assertIsNone(inventory.cat_id({}))
        self.assertIsNone(inventory.cat_id({"relationships": None}))

    def test_rich_song_record(self):
        r = {"id": "i.lib", "attributes": {"name": "Song", "artistName": "A", "albumName": "B"},
             "relationships": {"catalog": {"data": [{"id": "i.cat"}]}}}
        self.assertEqual(inventory.rich_song_record(r),
                         {"library_id": "i.lib", "catalog_id": "i.cat",
                          "name": "Song", "artist": "A", "album": "B"})

    def test_parse_next_offset(self):
        self.assertEqual(inventory.parse_next_offset("https://x/y?offset=200&limit=100", 100), 200)
        self.assertEqual(inventory.parse_next_offset(None, 100), 200)
        self.assertEqual(inventory.parse_next_offset("https://x/y", 300), 400)

    def test_parse_check_gone_args_groups_kinds(self):
        pairs = inventory.parse_check_gone_args(["songs", "i.1", "i.2", "albums", "i.3"])
        self.assertEqual(pairs, [("songs", "i.1"), ("songs", "i.2"), ("albums", "i.3")])
        with self.assertRaises(ValueError):
            inventory.parse_check_gone_args([])
        with self.assertRaises(ValueError):
            inventory.parse_check_gone_args(["i.1", "songs"])


class CatalogSearchTests(unittest.TestCase):
    def test_parse_search_args_defaults(self):
        # original apm-search.py: term = argv[0], types = argv[1] (quoted term!)
        self.assertEqual(catalog_search.parse_search_args(["take on me"]),
                         ("take on me", "songs,albums"))
        self.assertEqual(catalog_search.parse_search_args(["x", "songs"]), ("x", "songs"))
        with self.assertRaises(ValueError):
            catalog_search.parse_search_args([])

    def test_parse_lyrics_args_defaults(self):
        self.assertEqual(catalog_search.parse_lyrics_args(["i.1"]), ("i.1", 600))
        self.assertEqual(catalog_search.parse_lyrics_args(["i.1", "80"]), ("i.1", 80))
        with self.assertRaises(ValueError):
            catalog_search.parse_lyrics_args([])

    def test_format_search_results(self):
        body = {"results": {
            "songs": {"data": [{"id": "i.s", "attributes": {
                "artistName": "A", "name": "S", "albumName": "AL"}}]},
            "albums": {"data": [{"id": "i.a", "attributes": {"artistName": "A", "name": "AL"}}]},
            "playlists": {"data": [{"id": "pl.u-1", "attributes": {"name": "P"}}]},
        }}
        lines = catalog_search.format_search_results(body)
        self.assertEqual(lines[0], "== songs: 1")
        self.assertIn("id=i.s 'A' | 'S' | album='AL'", lines[1])
        self.assertIn("== playlists: 1", lines)
        self.assertEqual(catalog_search.format_search_results({}), [])

    def test_format_lyrics(self):
        reg = {"data": [{"attributes": {"ttml": "<tt>hi</tt>"}}]}
        syl = {"data": [{"attributes": {"ttml": "<smil/>", "text": "x"}}]}
        lines = catalog_search.format_lyrics(reg, syl, 600)
        self.assertEqual(lines[0], "=== regular lyrics ===")
        self.assertIn(repr("<tt>hi</tt>"), lines)
        self.assertIn("=== syllable lyrics (TTML head) ===", lines)
        self.assertEqual(catalog_search.format_lyrics("ERR boom", "ERR 404", 10)[0],
                         "=== regular lyrics ===")
        self.assertIn("ERR boom", catalog_search.format_lyrics("ERR boom", "ERR 404", 10))


class LyricsAuditTests(unittest.TestCase):
    def test_ttml_of(self):
        payload = json.dumps({"data": [{"attributes": {"ttml": "<smil/>"}}]})
        self.assertEqual(lyrics_audit.ttml_of(payload), b"<smil/>")
        self.assertIsNone(lyrics_audit.ttml_of(json.dumps({"data": [{"attributes": {}}]})))

    def test_classify_ttml(self):
        self.assertEqual(lyrics_audit.classify_ttml(b'<p itunes:timing="Word">x</p>'), "word-synced")
        self.assertEqual(lyrics_audit.classify_ttml(b'<p itunes:timing="Line">x</p>'), "line-synced")
        # r31 FIX: timing="None" means UNSYNCED — not line-synced
        self.assertEqual(lyrics_audit.classify_ttml(b'<p itunes:timing="None">x</p>'), "plain")
        self.assertEqual(
            lyrics_audit.classify_ttml(b'<p itunes:timing="None" begin="2s">x</p>'),
            "line-synced",
        )
        self.assertEqual(
            lyrics_audit.classify_ttml(b'<p begin="1.5s">x</p>'), "line-synced"
        )
        self.assertEqual(lyrics_audit.classify_ttml(b"<span>x</span>"), "plain")

    def test_merge_entries_buckets(self):
        data = {"matched": [{"catalog_id": "1"}], "disambiguated": [{"catalog_id": "2"}],
                "pass3": [{"catalog_id": "3"}], "fuzzy": [{"catalog_id": "4"}]}
        ids = [e["catalog_id"] for e in lyrics_audit.merge_entries(data)]
        self.assertEqual(ids, ["1", "2", "3", "4"])
        data2 = {"matched": [{"catalog_id": "1"}]}
        self.assertEqual(len(lyrics_audit.merge_entries(data2)), 1)

    def test_load_resume_keeps_good_classes_only(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "results.json"
            out.write_text(json.dumps({"results": [
                {"catalog_id": "1", "class": "plain"},
                {"catalog_id": "2", "class": "error"},
                {"catalog_id": "3", "class": "no-lyrics"},
            ]}), encoding="utf-8")
            done = lyrics_audit.load_resume(out)
        self.assertEqual(set(done), {"1", "3"})
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(lyrics_audit.load_resume(Path(td) / "missing.json"), {})

    def test_build_result_and_write_results(self):
        e = {"path": "/m/Lossless/A/01 x.flac", "catalog_id": "c1", "title": "x", "tree": "Lossless"}
        rec = lyrics_audit.build_result(e, "plain", "")
        self.assertEqual(rec["class"], "plain")
        self.assertEqual(rec["title"], "x")
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "results.json"
            lyrics_audit.write_results(out, [rec], 5)
            data = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual((data["done"], data["total"]), (1, 5))
        self.assertEqual(data["results"][0]["catalog_id"], "c1")


class HygieneScopeTests(unittest.TestCase):
    def test_file_artist_title(self):
        # layout: <root>/Music/<Tree>/<Artist>/<Album>/<file>
        artist, title = hygiene.file_artist_title(
            "/mnt/strm/Media/Music/Lossless/Artist Name/Album/01 Song Title.flac")
        self.assertEqual((artist, title), ("Artist Name", "Song Title"))
        artist, title = hygiene.file_artist_title(
            "/Music/Lossless/Live Band/Set/3 - Live.mp3")
        self.assertEqual((artist, title), ("Live Band", "Live"))

    def test_norm(self):
        self.assertEqual(hygiene.norm("The! Band (1999)"), "theband1999")
        self.assertEqual(hygiene.norm(None), "")

    def test_compare_artist_title(self):
        self.assertIsNone(hygiene.compare_artist_title("Yello", "Lemon", "YONEZU YELLO", "Lemon"))
        self.assertEqual(hygiene.compare_artist_title("A", "Song", "B", "Song"), "ARTIST")
        self.assertEqual(hygiene.compare_artist_title("A", "Song", "A", "Other"), "TITLE")

    def test_catalog_entry(self):
        payload = {"data": [{"attributes": {
            "name": "Song", "artistName": "A", "playParams": {"title": "Song"}}}]}
        self.assertEqual(hygiene.catalog_entry(payload), ("A", "Song"))
        payload2 = {"data": [{"attributes": {"name": "N", "playParams": {"artistName": "PA"}}}]}
        self.assertEqual(hygiene.catalog_entry(payload2), ("PA", "N"))


class HygieneLyricsAuditTests(unittest.TestCase):
    @staticmethod
    def _m4a_with_lyrics(payload: bytes) -> bytes:
        return struct.pack(">I", 8 + len(payload)) + b"\xa9lyr" + payload

    def test_m4a_embed(self):
        head = b"\x00\x00\x00\x08free" + self._m4a_with_lyrics(b"[00:01.00]hello") + b"trash"
        self.assertEqual(hygiene.m4a_embed(head), b"[00:01.00]hello")
        # r31 fix: ANY valid ©lyr payload is returned — plain (untimed)
        # lyrics must NOT be dropped (the old [ / LLRC guard misclassified
        # 176 sidecar siblings as "none" on 2026-12-16)
        plain = self._m4a_with_lyrics(b"just text")
        self.assertEqual(hygiene.m4a_embed(plain), b"just text")
        self.assertIsNone(hygiene.m4a_embed(b"no atom here"))

    def test_classify(self):
        self.assertEqual(hygiene.classify(None), "none")
        self.assertEqual(hygiene.classify(b"x<01:23.45><02:03.00>y"), "broken-doubletag")
        spaced = " ".join(f"<00:{i:02d}.00>w{i}" for i in range(12))
        self.assertEqual(hygiene.classify(spaced.encode()), "wordtags-spaced")
        self.assertEqual(hygiene.classify(b"<00:12.00>x"), "wordtags-nospace")
        self.assertEqual(hygiene.classify(b"[00:12.00]line one"), "line-level-lrc")
        self.assertEqual(hygiene.classify(b"plain lyrics here"), "plain-text")

    def test_flac_and_mp3_head(self):
        self.assertEqual(hygiene.flac_embed_head(b"xxLYRICSxx"), "has-lyrics-comment")
        self.assertEqual(hygiene.flac_embed_head(b"xxLyricsxx"), "has-lyrics-comment")
        self.assertEqual(hygiene.flac_embed_head(b"nothing"), "none")
        self.assertEqual(hygiene.mp3_embed_head(b"\xff\xfbUSLT\x00"), "USLT")
        self.assertEqual(hygiene.mp3_embed_head(b"\xff\xfbTIT2"), "none")

    def test_sibling_status(self):
        with tempfile.TemporaryDirectory() as td:
            stem = Path(td) / "01 Song"
            stem.with_suffix(".lrc").write_text("x", encoding="utf-8")
            stem.with_suffix(".m4a").write_bytes(b"!id3")
            sib = hygiene.sibling_status(str(stem) + ".lrc")
            self.assertEqual(sib, str(stem) + ".m4a")
            stem.with_suffix(".m4a").unlink()
            self.assertIsNone(hygiene.sibling_status(str(stem) + ".lrc"))

    def test_media_status_of(self):
        with tempfile.TemporaryDirectory() as td:
            m4a = Path(td) / "a.m4a"
            m4a.write_bytes(HygieneLyricsAuditTests._m4a_with_lyrics(b"[00:01.00]hi"))
            self.assertEqual(hygiene.media_status_of(str(m4a)), "line-level-lrc")
            flac = Path(td) / "a.flac"
            flac.write_bytes(b"fLaC\x00\x00\x00\x00LYRICS")
            self.assertEqual(hygiene.media_status_of(str(flac)), "has-lyrics-comment")
            self.assertIsNone(hygiene.media_status_of(str(Path(td) / "a.txt")))


class HygieneSidecarTests(unittest.TestCase):
    """Owner rule (2026-12-16): remove ALL .lrc whose sibling media carries
    embedded lyrics; keep when the sibling has no embed (sidecar is the only
    record) or there is no sibling. No CJK/format exclusions."""

    @staticmethod
    def _m4a_with_lyrics(payload: bytes) -> bytes:
        return struct.pack(">I", 8 + len(payload)) + b"\xa9lyr" + payload

    def _tree(self, root: Path):
        # SYNCED sibling -> remove
        (root / "Lossless" / "Artist A").mkdir(parents=True)
        (root / "Lossless" / "Artist A" / "01 synced.lrc").write_text("lrc", encoding="utf-8")
        (root / "Lossless" / "Artist A" / "01 synced.m4a").write_bytes(
            self._m4a_with_lyrics(b"[00:01.00]hello world this is synced"))
        # plain (untimed) sibling -> remove (owner rule: no format exclusion)
        (root / "Lossless" / "Artist B").mkdir(parents=True)
        (root / "Lossless" / "Artist B" / "01 plain.lrc").write_text("lrc", encoding="utf-8")
        (root / "Lossless" / "Artist B" / "01 plain.m4a").write_bytes(
            self._m4a_with_lyrics(b"a few words"))
        # sibling without embed -> keep
        (root / "Lossy" / "Artist C").mkdir(parents=True)
        (root / "Lossy" / "Artist C" / "01 noembed.lrc").write_text("lrc", encoding="utf-8")
        (root / "Lossy" / "Artist C" / "01 noembed.m4a").write_bytes(b"!id3notelyrics")
        # orphan sidecar -> keep
        (root / "Lossy" / "Artist D").mkdir(parents=True)
        (root / "Lossy" / "Artist D" / "01 orphan.lrc").write_text("lrc", encoding="utf-8")
        # @eaDir never scanned
        (root / "Lossless" / "@eaDir").mkdir(parents=True)
        (root / "Lossless" / "@eaDir" / "hidden.lrc").write_text("lrc", encoding="utf-8")

    def test_select_targets_owner_rule(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "Music"
            self._tree(root)
            targets, keep_no_embed, keep_orphan = hygiene.select_sidecar_targets(root)
            self.assertEqual(sorted(os.path.basename(t[0]) for t in targets),
                             ["01 plain.lrc", "01 synced.lrc"])
            self.assertEqual(sorted(t[2] for t in targets), ["SYNCED", "plain"])
            self.assertEqual([os.path.basename(k[0]) for k in keep_no_embed],
                             ["01 noembed.lrc"])
            self.assertEqual([os.path.basename(o) for o in keep_orphan],
                             ["01 orphan.lrc"])
            # @eaDir never scanned
            allp = [t[0] for t in targets] + [k[0] for k in keep_no_embed] + keep_orphan
            self.assertFalse(any("@eaDir" in p or "hidden.lrc" in p for p in allp))

    def test_sidecar_embed_state(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "x.m4a"
            p.write_bytes(self._m4a_with_lyrics(b"[00:01.00]hi there"))
            self.assertEqual(hygiene.sidecar_embed_state(str(p)), "SYNCED")
            p.write_bytes(self._m4a_with_lyrics(b"a few words"))
            self.assertEqual(hygiene.sidecar_embed_state(str(p)), "plain")
            p.write_bytes(b"no lyrics atom here")
            self.assertEqual(hygiene.sidecar_embed_state(str(p)), "none")
            self.assertEqual(
                hygiene.sidecar_embed_state(str(Path(td) / "missing.m4a")),
                "unreadable")

    def test_remove_sidecars_writes_log_before_deleting(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lrc = root / "01 x.lrc"
            lrc.write_text("lyrics", encoding="utf-8")
            m4a = root / "01 x.m4a"
            m4a.write_bytes(b"!id3")
            log = root / "removal-log.csv"
            hygiene.remove_sidecars([(str(lrc), str(m4a), "SYNCED")], log, "owner-rule")
            self.assertFalse(lrc.exists())
            self.assertTrue(m4a.exists())
            with open(log, encoding="utf-8") as f:
                rows = list(csv.reader(f))
        self.assertTrue(rows[0][0].startswith("# lrc sidecar removal"))
        self.assertEqual(rows[1], ["path", "sibling_media", "embed_state", "bytes", "mtime"])
        self.assertEqual(rows[2][:3], [str(lrc), str(m4a), "SYNCED"])


class KaraokeSnapshotTests(unittest.TestCase):
    def test_snapshot_age_hours(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertIsNone(karaoke.snapshot_age_hours(Path(td) / "nope.json"))
            p = Path(td) / "snap.json"
            p.write_text("{}")
            mtime = os.path.getmtime(p)
            self.assertAlmostEqual(karaoke.snapshot_age_hours(p, now=mtime + 3600), 1.0)
            self.assertLess(karaoke.snapshot_age_hours(p),
                            karaoke.SNAPSHOT_MAX_AGE_HOURS)


class CloudDeleteCascadeTests(unittest.TestCase):
    """r31 lesson: APM album deletes cascade to child song items; the
    preflight report must be artist-aware (two "Thrive" albums existed)."""

    SONGS: ClassVar[list] = [
        {"library_id": "i.1", "name": "Love Is Gone", "artist": "SLANDER",
         "album": "Thrive"},
        {"library_id": "i.2", "name": "Broken Together", "artist": "Casting Crowns",
         "album": "Thrive"},
        {"library_id": "i.3", "name": "Money", "artist": "Pink Floyd",
         "album": "The Dark Side of the Moon"},
    ]

    def test_album_children_artist_aware(self):
        kids = cloud_delete.album_children("Thrive", "SLANDER", self.SONGS)
        self.assertEqual([k["library_id"] for k in kids], ["i.1"])
        # no artist filter -> exact album-name match only (both Thrives)
        self.assertEqual(len(cloud_delete.album_children("thrive", "", self.SONGS)), 2)
        self.assertEqual(cloud_delete.album_children("Nonexistent", "X", self.SONGS), [])

    def test_preflight_cascade_missing_inventory(self):
        with tempfile.TemporaryDirectory() as td:
            orig = cloud_delete.rich_inventory_path
            cloud_delete.rich_inventory_path = lambda: Path(td) / "none.json"
            self.addCleanup(setattr, cloud_delete, "rich_inventory_path", orig)
            lines = []
            cloud_delete.preflight_cascade(
                [{"kind": "albums", "title": "X", "artist": "Y"}],
                log=lines.append)
            self.assertTrue(any("skipped" in line for line in lines))

    def test_preflight_cascade_reports_children(self):
        with tempfile.TemporaryDirectory() as td:
            inv = Path(td) / "cloud-songs-rich.json"
            inv.write_text(json.dumps({"songs": self.SONGS}))
            orig = cloud_delete.rich_inventory_path
            cloud_delete.rich_inventory_path = lambda: inv
            self.addCleanup(setattr, cloud_delete, "rich_inventory_path", orig)
            lines = []
            cloud_delete.preflight_cascade(
                [{"kind": "albums", "title": "Thrive", "artist": "SLANDER"},
                 {"kind": "songs", "title": "Money", "artist": "Pink Floyd"}],
                log=lines.append)
            self.assertTrue(any("child song(s): Love Is Gone" in line for line in lines))
            self.assertTrue(any("CASCADE" in line for line in lines))
            # songs-kind items are never preflighted
            self.assertFalse(any("Money" in line for line in lines))


class HygieneTimingTests(unittest.TestCase):
    def test_classify_timing(self):
        self.assertEqual(
            hygiene.classify_timing('<smil><body><div><p itunes:timing="Word">x</p></div></body></smil>'),
            ("word-synced", "Word", 0),
        )
        self.assertEqual(hygiene.classify_timing('<p itunes:timing="Line">x</p>'),
                         ("line-synced", "Line", 0))
        self.assertEqual(hygiene.classify_timing('<span begin="1s">x</span>'),
                         ("line-synced", "absent", 1))
        # r31-style fix: timing="None" with begin markers is line-synced
        self.assertEqual(
            hygiene.classify_timing('<p itunes:timing="None"><span begin="2s">x</span></p>'),
            ("line-synced", "None", 1),
        )
        self.assertEqual(hygiene.classify_timing('<p itunes:timing="None">x</p>'),
                         ("plain", "None", 0))
        self.assertEqual(hygiene.classify_timing("<p>x</p>"), ("plain", "absent", 0))


class SessionPathTests(unittest.TestCase):
    def test_defaults_match_container_layout(self):
        saved = {k: os.environ.pop(k, None) for k in
                 ("LIBRARYSYNC_AUTH", "LIBRARYSYNC_ARTIFACTS", "LIBRARYSYNC_TOOLS",
                  "LIBRARYSYNC_MUSIC", "LIBRARYSYNC_CONFIG_DIR", "LIBRARYSYNC_MUSIC_ROOT")}
        try:
            from gamdl.librarysync import session

            self.assertEqual(str(session.auth_path()), "/config/.gamdl/apple-auth.json")
            self.assertEqual(str(session.artifacts_dir()), "/artifacts")
            self.assertEqual(str(session.tools_dir()), "/tools")
            self.assertEqual(str(session.music_dir()), "/music")
            self.assertEqual(session.DEFAULT_LANGUAGE, "en-US")
        finally:
            for k, v in saved.items():
                if v is not None:
                    os.environ[k] = v

    def test_env_overrides(self):
        os.environ["LIBRARYSYNC_ARTIFACTS"] = "/tmp/elsewhere"
        try:
            from gamdl.librarysync import session

            self.assertEqual(str(session.artifacts_dir()), "/tmp/elsewhere")
            self.assertEqual(str(session.artifacts_dir() / "add-plan.json"),
                             "/tmp/elsewhere/add-plan.json")
        finally:
            del os.environ["LIBRARYSYNC_ARTIFACTS"]


if __name__ == "__main__":
    unittest.main()