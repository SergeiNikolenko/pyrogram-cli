import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import click
from pyrogram.errors import UsernameNotOccupied

from tgcli.client import fmt_peer
from tgcli.peers import PeerStore, matches, peer_record, resolve_chat, sync_peers


def person(peer_id=1, name="Алёна", username="alena_work"):
    return SimpleNamespace(id=peer_id, first_name=name, last_name="Иванова", username=username)


class PeerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = PeerStore(Path(folder.name) / "peers.db")

    async def snapshot(self, peers):
        self.store.observe(peers, dialogs=True, complete=True)
        self.store.observe([], contacts=True, complete=True)

    async def test_name_and_bare_username_both_resolve(self):
        await self.snapshot([person()])
        app = SimpleNamespace(get_chat=AsyncMock(return_value=person()))
        self.assertEqual(await resolve_chat(app, "  АЛЕНА   Иванова ", self.store), 1)
        app.get_chat.assert_not_awaited()
        self.assertEqual(await resolve_chat(app, "alena_work", self.store), 1)
        self.assertEqual(fmt_peer(person()), "Алёна Иванова (@alena_work)")
        self.assertTrue(matches(peer_record(person()), "Иванова"))
        app.get_chat.assert_awaited_once_with("@alena_work")

    async def test_duplicate_names_refuse_to_choose_first(self):
        await self.snapshot([person(), person(2, username="another_person")])
        with self.assertRaisesRegex(click.ClickException, "Ambiguous.*1:.*2:"):
            await resolve_chat(SimpleNamespace(), "Алёна Иванова", self.store)

    async def test_full_snapshot_includes_contacts_and_dialogs_after_200(self):
        async def dialogs():
            for i in range(300):
                yield SimpleNamespace(chat=person(i + 100, name=f"Person {i}", username=None))
        app = SimpleNamespace(get_dialogs=dialogs, get_contacts=AsyncMock(return_value=[person(9, name="Contact")]))
        self.assertEqual(await resolve_chat(app, "Person 299 Иванова", self.store), 399)
        self.assertEqual(await resolve_chat(app, "Contact Иванова", self.store), 9)
        self.assertEqual(len(self.store.records()), 301)

    async def test_alias_and_old_names_survive_renames_but_old_username_does_not(self):
        await self.snapshot([person()])
        self.store.alias(1, "Коллега из проекта")
        await self.snapshot([person(name="Новое имя", username="new_username")])
        app = SimpleNamespace(get_chat=AsyncMock(side_effect=UsernameNotOccupied))
        self.assertEqual(await resolve_chat(app, "Коллега из проекта", self.store), 1)
        self.assertEqual(await resolve_chat(app, "Алёна Иванова", self.store), 1)
        self.assertEqual(self.store.lookup("alena_work"), [])
        self.store.alias(1, "Коллега из проекта", remove=True)
        self.assertEqual(self.store.lookup("Коллега из проекта"), [])

    async def test_alias_collision_is_also_ambiguous(self):
        await self.snapshot([person(), person(2, name="Other")])
        self.store.alias(1, "Проект")
        self.store.alias(2, "Проект")
        with self.assertRaisesRegex(click.ClickException, "Ambiguous"):
            await resolve_chat(SimpleNamespace(), "Проект", self.store)

    async def test_explicit_username_always_uses_current_telegram_owner(self):
        await self.snapshot([person()])
        app = SimpleNamespace(get_chat=AsyncMock(return_value=person(77)))
        self.assertEqual(await resolve_chat(app, "@alena_work", self.store), 77)
        app.get_chat.assert_awaited_once_with("@alena_work")
        self.assertEqual(self.store.lookup("alena_work")[0]["id"], 77)

    async def test_bare_username_is_revalidated_after_reassignment(self):
        await self.snapshot([person()])
        app = SimpleNamespace(get_chat=AsyncMock(return_value=person(77)))
        self.assertEqual(await resolve_chat(app, "alena_work", self.store), 77)
        self.assertEqual(len(self.store.lookup("alena_work")), 1)

    async def test_unique_first_name_resolves_and_repeated_first_name_is_ambiguous(self):
        await self.snapshot([person()])
        self.assertEqual(await resolve_chat(SimpleNamespace(), "Алёна", self.store), 1)
        await self.snapshot([person(), person(2, username="different")])
        with self.assertRaisesRegex(click.ClickException, "Ambiguous"):
            await resolve_chat(SimpleNamespace(), "Алёна", self.store)

    async def test_numeric_ids_do_not_refresh_or_connect(self):
        self.assertEqual(await resolve_chat(SimpleNamespace(), "-100123", self.store), -100123)

    async def test_failed_sync_does_not_mark_partial_snapshot_complete(self):
        async def dialogs():
            yield SimpleNamespace(chat=person())
        app = SimpleNamespace(get_dialogs=dialogs, get_contacts=AsyncMock(side_effect=RuntimeError("offline")))
        with self.assertRaisesRegex(RuntimeError, "offline"):
            await sync_peers(app, self.store)
        self.assertFalse(self.store.fresh())
        self.assertEqual(self.store.records(), [])

    async def test_reserved_aliases_are_rejected(self):
        await self.snapshot([person()])
        for name in ("", "me", "self", "123", "-1001", "@alena"):
            with self.subTest(name=name), self.assertRaises(click.ClickException):
                self.store.alias(1, name)

    async def test_database_is_private(self):
        await self.snapshot([person()])
        self.assertEqual(self.store.path.stat().st_mode & 0o777, 0o600)
