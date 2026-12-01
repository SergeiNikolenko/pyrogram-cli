import asyncio
import fcntl
import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import click
from click.testing import CliRunner
from pyrogram.errors import PeerIdInvalid
from pyrogram import raw

from tgcli.cli import _connected, main
from tgcli.client import TelegramClient
from tgcli.peers import PeerStore
from tgcli.session import session_lock


def msg(message_id, chat_id=123):
    return SimpleNamespace(id=message_id, date=datetime(2026, 10, 1), text="sample",
                           chat=SimpleNamespace(id=chat_id, title="Public channel"))


class CliTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        environment = patch.dict(os.environ, {"TGCLI_PEERS_DB": str(self.folder / "peers.db"),
                                               "TGCLI_SESSION": str(self.folder / "session")})
        environment.start()
        self.addCleanup(environment.stop)

    def test_global_search_uses_server_api_without_dialog_limit(self):
        async def search(query, limit):
            yield msg(999)
        app = SimpleNamespace(start=AsyncMock(), stop=AsyncMock(), search_global=search)
        with patch("tgcli.cli.build_client", return_value=app):
            result = CliRunner().invoke(main, ["search", "sample", "--json", "-n", "1"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn('"id": 999', result.output)
        app.stop.assert_awaited_once()

    def test_partial_search_is_visible_and_returns_failure(self):
        async def search(chat_id, query, limit):
            if chat_id == 1:
                raise PeerIdInvalid
            yield msg(8, chat_id)
        app = SimpleNamespace(start=AsyncMock(), stop=AsyncMock(), search_messages=search)
        with patch("tgcli.cli.build_client", return_value=app):
            result = CliRunner().invoke(main, ["search", "sample", "--chat", "1", "--chat", "2", "--json"])
        self.assertEqual(result.exit_code, 1)
        self.assertIn("Search failed in chat 1", result.output)
        self.assertIn("incomplete", result.output)
        self.assertIn('"id": 8', result.output)
        app.stop.assert_awaited_once()

    def test_export_releases_between_batches_and_resume_has_no_duplicates(self):
        connections = []
        async def history(chat_id, limit, max_id=0):
            for message_id in [7, 6, 5, 4, 3, 2, 1]:
                if not max_id or message_id <= max_id:
                    yield msg(message_id)
                    limit -= 1
                    if limit == 0:
                        return
        def client():
            app = SimpleNamespace(start=AsyncMock(), stop=AsyncMock(), get_chat_history=history)
            connections.append(app)
            return app
        output = self.folder / "export.jsonl"
        with patch("tgcli.cli.build_client", side_effect=client):
            first = CliRunner().invoke(main, ["export", "123", str(output), "-n", "3", "--batch-size", "2"])
            second = CliRunner().invoke(main, ["export", "123", str(output), "-n", "3", "--resume", "--batch-size", "2"])
        self.assertEqual(first.exit_code, 0, first.output)
        self.assertEqual(second.exit_code, 0, second.output)
        records = [json.loads(line) for line in output.read_text().splitlines()]
        self.assertEqual([r["id"] for r in records], [7, 6, 5, 4, 3, 2])
        self.assertEqual(len(connections), 6)  # resolve + two page connections, per run
        for app in connections:
            app.stop.assert_awaited_once()

    def test_resume_rejects_wrong_chat_without_modifying_output(self):
        output = self.folder / "export.jsonl"
        original = json.dumps({"id": 7, "chat_id": 456}) + "\n"
        output.write_text(original)
        app = SimpleNamespace(start=AsyncMock(), stop=AsyncMock())
        with patch("tgcli.cli.build_client", return_value=app):
            result = CliRunner().invoke(main, ["export", "123", str(output), "--resume"])
        self.assertEqual(result.exit_code, 1)
        self.assertIn("different chat", result.output)
        self.assertEqual(output.read_text(), original)

    def test_incomplete_export_line_is_preserved(self):
        output = self.folder / "export.jsonl"
        output.write_text('{"id":')
        with patch("tgcli.cli.build_client") as client:
            result = CliRunner().invoke(main, ["export", "123", str(output), "--resume"])
        self.assertEqual(result.exit_code, 1)
        self.assertEqual(output.read_text(), '{"id":')
        client.assert_not_called()

    def test_export_does_not_overwrite_an_existing_file(self):
        output = self.folder / "export.jsonl"
        output.write_text("keep")
        result = CliRunner().invoke(main, ["export", "123", str(output)])
        self.assertEqual(result.exit_code, 1)
        self.assertEqual(output.read_text(), "keep")

    def test_single_message_keeps_context_after_refactoring(self):
        app = SimpleNamespace(start=AsyncMock(), stop=AsyncMock(),
                              get_messages=AsyncMock(return_value=SimpleNamespace(**vars(msg(7)), empty=False)))
        with patch("tgcli.cli.build_client", return_value=app):
            result = CliRunner().invoke(main, ["message", "123", "7"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn('"chat_id": 123', result.output)

    def test_offline_address_book_does_not_build_a_telegram_client(self):
        with patch("tgcli.cli.build_client") as client:
            result = CliRunner().invoke(main, ["peers", "list", "--json"])
        self.assertEqual(result.exit_code, 0, result.output)
        client.assert_not_called()

    def test_send_to_an_ambiguous_name_never_calls_send_api(self):
        people = [SimpleNamespace(id=i, first_name="Same", last_name="Name", username=None) for i in (1, 2)]
        store = PeerStore()
        store.observe(people, dialogs=True, complete=True)
        store.observe([], contacts=True, complete=True)
        app = SimpleNamespace(start=AsyncMock(), stop=AsyncMock(), send_message=AsyncMock())
        with patch("tgcli.cli.build_client", return_value=app):
            result = CliRunner().invoke(main, ["send", "Same Name", "test"])
        self.assertEqual(result.exit_code, 1)
        self.assertIn("Ambiguous", result.output)
        app.send_message.assert_not_awaited()

    def test_second_export_writer_is_rejected(self):
        output = self.folder / "export.jsonl"
        original = json.dumps({"id": 7, "chat_id": 123}) + "\n"
        output.write_text(original)
        app = SimpleNamespace(start=AsyncMock(), stop=AsyncMock())
        with output.open("a") as holder:
            fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch("tgcli.cli.build_client", return_value=app):
                result = CliRunner().invoke(main, ["export", "123", str(output), "--resume"])
        self.assertEqual(result.exit_code, 1)
        self.assertIn("Another export", result.output)
        self.assertEqual(output.read_text(), original)

    def test_history_offset_id_translates_to_inclusive_max_id(self):
        seen_calls = []
        async def history(chat_id, **kwargs):
            seen_calls.append(kwargs)
            yield msg(9, chat_id)
        app = SimpleNamespace(start=AsyncMock(), stop=AsyncMock(), get_chat_history=history)
        with patch("tgcli.cli.build_client", return_value=app):
            res = CliRunner().invoke(main, ["history", "123", "-n", "2", "--offset-id", "10", "--json"])
            res_min = CliRunner().invoke(main, ["history", "123", "-n", "2", "--offset-id", "1", "--json"])
        self.assertEqual(res.exit_code, 0, res.output)
        self.assertEqual(res_min.exit_code, 0, res_min.output)
        self.assertEqual(seen_calls, [{"limit": 2, "max_id": 9}])
        self.assertEqual(res_min.output, "")


class LockTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        environment = patch.dict(os.environ, {"TGCLI_SESSION": str(self.folder / "session"), "TGCLI_LOCK_TIMEOUT": "0"})
        environment.start()
        self.addCleanup(environment.stop)

    async def test_second_holder_fails_then_acquires_after_release(self):
        async with session_lock():
            with self.assertRaisesRegex(click.ClickException, "Session busy"):
                async with session_lock():
                    self.fail("Concurrent acquisition must fail")
        async with session_lock():
            pass

    async def test_waiting_task_takes_lock_after_current_holder_releases(self):
        entered = asyncio.Event()
        async def waiter():
            async with session_lock():
                entered.set()
        with patch.dict(os.environ, {"TGCLI_LOCK_TIMEOUT": "2"}):
            async with session_lock():
                task = asyncio.create_task(waiter())
                await asyncio.sleep(0.15)
                self.assertFalse(entered.is_set())
            await task
        self.assertTrue(entered.is_set())

    async def test_operation_error_stops_client_and_releases_session(self):
        app = SimpleNamespace(start=AsyncMock(), stop=AsyncMock())
        with patch("tgcli.cli.build_client", return_value=app):
            with self.assertRaisesRegex(RuntimeError, "operation failed"):
                async with _connected():
                    raise RuntimeError("operation failed")
        app.stop.assert_awaited_once()
        async with session_lock():
            pass

    async def test_cleanup_error_does_not_hide_original_failure(self):
        app = SimpleNamespace(start=AsyncMock(), stop=AsyncMock(side_effect=RuntimeError("stop failed")))
        with patch("tgcli.cli.build_client", return_value=app):
            with self.assertRaisesRegex(RuntimeError, "operation failed"):
                async with _connected():
                    raise RuntimeError("operation failed")
        async with session_lock():
            pass

    async def test_partial_startup_is_disconnected(self):
        app = SimpleNamespace(start=AsyncMock(side_effect=RuntimeError("start failed")),
                              is_connected=True, is_initialized=False, disconnect=AsyncMock())
        with patch("tgcli.cli.build_client", return_value=app):
            with self.assertRaisesRegex(RuntimeError, "start failed"):
                async with _connected():
                    self.fail("Startup should fail")
        app.disconnect.assert_awaited_once()

    async def test_raw_topic_header_is_saved_and_flood_wait_sleep_is_disabled(self):
        response = SimpleNamespace(messages=[SimpleNamespace(id=8, peer_id=raw.types.PeerChannel(channel_id=1),
            reply_to=raw.types.MessageReplyHeader(reply_to_msg_id=5, forum_topic=True))])
        client = TelegramClient("unused", in_memory=True, api_id=1, api_hash="test")
        with patch("pyrogram.Client.invoke", new=AsyncMock(return_value=response)) as invoke:
            await client.invoke(raw.functions.help.GetConfig(), sleep_threshold=60)
        self.assertEqual(invoke.await_args.kwargs["sleep_threshold"], 0)
        self.assertTrue(client.reply_headers[(-1000000000001, 8)]["is_topic_message"])

    async def test_story_reply_header_does_not_crash_invoke(self):
        response = SimpleNamespace(messages=[SimpleNamespace(id=9, peer_id=raw.types.PeerChannel(channel_id=1),
            reply_to=raw.types.MessageReplyStoryHeader(peer=raw.types.PeerUser(user_id=2), story_id=5))])
        client = TelegramClient("unused", in_memory=True, api_id=1, api_hash="test")
        with patch("pyrogram.Client.invoke", new=AsyncMock(return_value=response)):
            await client.invoke(raw.functions.help.GetConfig())
        self.assertEqual(client.reply_headers, {})
