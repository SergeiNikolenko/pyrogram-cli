import tempfile
import os
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import click
from click.testing import CliRunner
from pyrogram import enums

from tgcli.cli import main
from tgcli.media import download_attachment, download_name, media_metadata


def photo(message_id=7, group=None):
    return SimpleNamespace(id=message_id, empty=False, text=None, caption="caption",
                           date=datetime(2026, 9, 30), media=enums.MessageMediaType.PHOTO,
                           media_group_id=group,
                           photo=SimpleNamespace(width=1280, height=720, file_size=123))


class DownloadTests(unittest.IsolatedAsyncioTestCase):
    async def test_streams_to_disk_and_refuses_overwrite(self):
        async def download(message, file_name):
            Path(file_name).write_bytes(b"photo bytes")
            return file_name

        app = SimpleNamespace(download_media=AsyncMock(side_effect=download))
        with tempfile.TemporaryDirectory() as folder:
            destination = Path(folder) / "photo.jpg"
            result = await download_attachment(app, photo(), destination)
            self.assertEqual(result["bytes"], 11)
            self.assertEqual(destination.read_bytes(), b"photo bytes")
            with self.assertRaises(click.ClickException):
                await download_attachment(app, photo(), destination)
            self.assertEqual(app.download_media.await_count, 1)
            self.assertEqual(list(Path(folder).iterdir()), [destination])

    async def test_failed_download_leaves_no_file_or_temp_directory(self):
        app = SimpleNamespace(download_media=AsyncMock(return_value=None))
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(click.ClickException):
                await download_attachment(app, photo(), Path(folder) / "photo.jpg")
            self.assertEqual(list(Path(folder).iterdir()), [])

    async def test_existing_symlink_is_not_followed(self):
        with tempfile.TemporaryDirectory() as folder:
            destination = Path(folder) / "photo.jpg"
            destination.symlink_to(Path(folder) / "missing")
            app = SimpleNamespace(download_media=AsyncMock())
            with self.assertRaises(click.ClickException):
                await download_attachment(app, photo(), destination)
            app.download_media.assert_not_awaited()

    async def test_file_created_during_download_is_preserved(self):
        with tempfile.TemporaryDirectory() as folder:
            destination = Path(folder) / "photo.jpg"

            async def download(message, file_name):
                Path(file_name).write_bytes(b"download")
                destination.write_bytes(b"other writer")
                return file_name

            app = SimpleNamespace(download_media=AsyncMock(side_effect=download))
            with self.assertRaises(click.ClickException):
                await download_attachment(app, photo(), destination)
            self.assertEqual(destination.read_bytes(), b"other writer")
            self.assertEqual(list(Path(folder).iterdir()), [destination])

    async def test_rich_message_attachment_downloads_embedded_media_object(self):
        video = SimpleNamespace(file_name="clip.mp4", mime_type="video/mp4", file_size=5, width=640, height=360)
        msg = SimpleNamespace(
            id=4493,
            media=None,
            rich_message=SimpleNamespace(blocks=[SimpleNamespace(video=video)]),
        )

        async def download(target, file_name):
            self.assertIs(target, video)
            Path(file_name).write_bytes(b"video")
            return file_name

        app = SimpleNamespace(download_media=AsyncMock(side_effect=download))
        with tempfile.TemporaryDirectory() as folder:
            destination = Path(folder) / download_name(msg, -1001)
            result = await download_attachment(app, msg, destination)
            self.assertEqual(result["bytes"], 5)
            self.assertEqual(destination.name, "-1001_4493_clip.mp4")


class MetadataTests(unittest.TestCase):
    def test_photo_size_and_album_are_visible(self):
        metadata = media_metadata(photo(group="album"))
        self.assertEqual(metadata["media"], "photo")
        self.assertEqual(metadata["media_group_id"], "album")
        self.assertEqual(metadata["width"], 1280)
        self.assertEqual(metadata["mime_type"], "image/jpeg")

    def test_document_filename_cannot_escape_output_directory(self):
        msg = SimpleNamespace(id=7, document=SimpleNamespace(file_name="../../evil\\image.png"))
        name = download_name(msg, -100123)
        self.assertEqual(name, "-100123_7_image.png")
        self.assertNotIn("/", name)


class CommandTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        environment = patch.dict(os.environ, {"TGCLI_PEERS_DB": str(Path(folder.name) / "peers.db"),
                                               "TGCLI_SESSION": str(Path(folder.name) / "session")})
        environment.start()
        self.addCleanup(environment.stop)

    def test_photos_uses_server_photo_filter_and_stops_client(self):
        async def messages(*args, **kwargs):
            yield photo()

        app = SimpleNamespace(start=AsyncMock(), stop=AsyncMock(), search_messages=messages)
        with patch("tgcli.cli.build_client", return_value=app), \
             patch("tgcli.cli._resolve_chat", new=AsyncMock(return_value=123)), \
             patch.object(app, "search_messages", wraps=messages) as search:
            result = CliRunner().invoke(main, ["photos", "123", "-n", "1", "--json", "--offset", "2"])
        self.assertEqual(result.exit_code, 0, result.output)
        search.assert_called_once_with(123, "", offset=2, filter=enums.MessagesFilter.PHOTO, limit=1)
        self.assertIn('"width": 1280', result.output)
        app.stop.assert_awaited_once()

    def test_album_downloads_every_member_and_reports_paths(self):
        app = SimpleNamespace(start=AsyncMock(), stop=AsyncMock(),
                              get_messages=AsyncMock(return_value=photo(group="album")),
                              get_media_group=AsyncMock(return_value=[photo(7), photo(8)]))
        with patch("tgcli.cli.build_client", return_value=app), \
             patch("tgcli.cli._resolve_chat", new=AsyncMock(return_value=123)), \
             patch("tgcli.cli.download_attachment", new=AsyncMock(return_value={"bytes": 123})) as download:
            result = CliRunner().invoke(main, ["download", "123", "7", "--album", "-o", "photos"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(download.await_count, 2)
        self.assertEqual(download.await_args_list[1].args[2], Path("photos/123_8_photo.jpg"))
        app.stop.assert_awaited_once()

    def test_photo_limit_zero_is_rejected_before_connecting(self):
        with patch("tgcli.cli.build_client") as client:
            result = CliRunner().invoke(main, ["photos", "123", "-n", "0"])
        self.assertEqual(result.exit_code, 2)
        client.assert_not_called()


if __name__ == "__main__":
    unittest.main()
