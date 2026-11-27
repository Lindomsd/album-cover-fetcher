"""Unit tests for Album Cover Fetcher."""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import app


SAMPLE_JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 32
SAMPLE_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
SAMPLE_WEBP = b"RIFF\x20\x00\x00\x00WEBP" + b"\x00" * 32
SAMPLE_GIF = b"GIF89a" + b"\x00" * 32


class SafeFilenameTests(unittest.TestCase):
    def test_sanitizes_illegal_chars_and_trailing_dots_spaces(self) -> None:
        self.assertEqual(app.safe_filename('What/Ever: "Live"? . '), "What_Ever_ _Live__")

    def test_guards_windows_reserved_device_names(self) -> None:
        self.assertEqual(app.safe_filename("CON"), "CON_")
        self.assertEqual(app.safe_filename("aux"), "aux_")
        self.assertEqual(app.safe_filename("LPT1"), "LPT1_")
        self.assertEqual(app.safe_filename("com3.cover"), "com3.cover_")

    def test_empty_returns_default(self) -> None:
        self.assertEqual(app.safe_filename("   ...  "), "Album Cover")


class ImageFormatTests(unittest.TestCase):
    def test_detect_image_format(self) -> None:
        self.assertEqual(app.detect_image_format(SAMPLE_JPEG), "jpg")
        self.assertEqual(app.detect_image_format(SAMPLE_PNG), "png")
        self.assertEqual(app.detect_image_format(SAMPLE_WEBP), "webp")
        self.assertEqual(app.detect_image_format(SAMPLE_GIF), "gif")
        self.assertIsNone(app.detect_image_format(b"<html>error</html>"))

    def test_prepare_cover_bytes_jpeg_passthrough(self) -> None:
        data, ext = app.prepare_cover_bytes(SAMPLE_JPEG)
        self.assertEqual(ext, ".jpg")
        self.assertEqual(data, SAMPLE_JPEG)

    def test_prepare_cover_bytes_rejects_non_image(self) -> None:
        with self.assertRaises(ValueError):
            app.prepare_cover_bytes(b"not an image")


class FolderInferenceAndScanTests(unittest.TestCase):
    def test_infer_artist_album_from_folder(self) -> None:
        self.assertEqual(
            app.infer_artist_album_from_folder(Path("/music/Pink Floyd - Animals")),
            ("Pink Floyd", "Animals"),
        )
        self.assertEqual(
            app.infer_artist_album_from_folder(Path("/music/Miles Davis - Kind of Blue/CD 1")),
            ("Miles Davis", "Kind of Blue"),
        )
        self.assertEqual(
            app.infer_artist_album_from_folder(Path("/music/In Rainbows")),
            ("", "In Rainbows"),
        )

    def test_scan_album_folders_includes_root_and_skips_junk(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "01.mp3").write_bytes(b"")
            (root / "._01.mp3").write_bytes(b"")
            album_dir = root / "Artist - Album"
            album_dir.mkdir()
            (album_dir / "track.flac").write_bytes(b"")
            trash_dir = root / "$RECYCLE.BIN"
            trash_dir.mkdir()
            (trash_dir / "deleted.mp3").write_bytes(b"")
            linux_trash = root / ".Trash-1000"
            linux_trash.mkdir()
            (linux_trash / "old.mp3").write_bytes(b"")

            logs: list[str] = []
            with mock.patch("app.MutagenFile", return_value=None):
                albums = app.scan_album_folders(root, logs.append)

            folders = {a.folder for a in albums}
            self.assertIn(root, folders)
            self.assertIn(album_dir, folders)
            self.assertNotIn(trash_dir, folders)
            self.assertNotIn(linux_trash, folders)

            matched = [a for a in albums if a.folder == album_dir][0]
            self.assertEqual(matched.artist, "Artist")
            self.assertEqual(matched.album, "Album")

    def test_find_existing_cover_case_insensitive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            cover = folder / "kind of blue.JPG"
            cover.write_bytes(SAMPLE_JPEG)
            found = app.find_existing_cover(folder, "Kind of Blue")
            self.assertEqual(found, cover)


class ArtworkMatchingTests(unittest.TestCase):
    def test_apple_music_prefers_matching_artist_and_falls_back_size(self) -> None:
        itunes_payload = {
            "results": [
                {
                    "artistName": "Other Artist",
                    "collectionName": "Blue",
                    "artworkUrl100": "https://example.com/other/100x100bb.jpg",
                },
                {
                    "artistName": "Joni Mitchell",
                    "collectionName": "Blue",
                    "artworkUrl100": "https://example.com/joni/100x100bb.jpg",
                },
            ]
        }

        def fake_request_bytes(url: str, cancel_event=None) -> bytes:
            if "joni/1200x1200bb" in url:
                raise ValueError("404")
            if "joni/600x600bb" in url:
                return SAMPLE_JPEG
            raise AssertionError(f"Unexpected artwork URL: {url}")

        with mock.patch("app.request_json", return_value=itunes_payload), mock.patch(
            "app.request_bytes", side_effect=fake_request_bytes
        ):
            result = app.find_apple_music_artwork("Joni Mitchell", "Blue")
        self.assertEqual(result, SAMPLE_JPEG)

    def test_musicbrainz_strips_edition_suffix_on_retry(self) -> None:
        seen_urls: list[str] = []

        def fake_request_json(url: str, cancel_event=None):
            seen_urls.append(url)
            if "musicbrainz.org" in url:
                if "Deluxe" in url:
                    return {"releases": []}
                return {"releases": [{"id": "rel-123"}]}
            if "coverartarchive.org/release/rel-123" in url:
                return {"images": [{"front": True, "image": "https://caa.example/front.jpg"}]}
            raise AssertionError(f"Unexpected URL: {url}")

        with mock.patch("app._wait_musicbrainz_rate_limit", return_value=False), mock.patch(
            "app.request_json", side_effect=fake_request_json
        ), mock.patch("app.request_bytes", return_value=SAMPLE_JPEG):
            result = app.find_cover_art_archive("Artist", "Great Album (Deluxe Edition)")

        self.assertEqual(result, SAMPLE_JPEG)
        self.assertEqual(len(seen_urls), 3)


class ProcessLibraryAndCliTests(unittest.TestCase):
    def test_dry_run_does_not_write_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            album_dir = root / "Artist - Album"
            album_dir.mkdir()
            (album_dir / "01.mp3").write_bytes(b"")

            with mock.patch("app.MutagenFile", return_value=None), mock.patch(
                "app.fetch_cover", return_value=(SAMPLE_JPEG, "Mock Source")
            ):
                summary = app.process_library(root, dry_run=True)

            self.assertEqual(summary.saved, 1)
            self.assertFalse((album_dir / "Album.jpg").exists())

    def test_saves_cover_and_skips_existing_unless_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            album_dir = root / "Artist - Album"
            album_dir.mkdir()
            (album_dir / "01.mp3").write_bytes(b"")

            with mock.patch("app.MutagenFile", return_value=None), mock.patch(
                "app.fetch_cover", return_value=(SAMPLE_JPEG, "Mock Source")
            ):
                first = app.process_library(root, overwrite=False)
                second = app.process_library(root, overwrite=False)
                third = app.process_library(root, overwrite=True)

            self.assertEqual(first.saved, 1)
            self.assertTrue((album_dir / "Album.jpg").is_file())
            self.assertEqual(second.skipped, 1)
            self.assertEqual(third.saved, 1)

    def test_cancel_event_stops_processing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            album_dir = root / "Artist - Album"
            album_dir.mkdir()
            (album_dir / "01.mp3").write_bytes(b"")
            cancel = threading.Event()
            cancel.set()

            summary = app.process_library(root, cancel_event=cancel)
            self.assertTrue(summary.cancelled)

    def test_cli_nonexistent_folder_returns_nonzero(self) -> None:
        code = app.main(["--cli", "/path/that/does/not/exist/anywhere"])
        self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()
