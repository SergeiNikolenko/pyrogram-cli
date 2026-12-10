import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from click.testing import CliRunner
from pyrogram import enums
from pyrogram.errors import UserNotParticipant

from tgcli.cli import main


def user(uid):
    return NS(id=uid, first_name=f"User {uid}", last_name=None, username=None)


def member(uid, status, restrict=False):
    return NS(user=user(uid), status=status, privileges=NS(can_restrict_members=restrict))


class MembershipTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        env = patch.dict(os.environ, {"TGCLI_SESSION": str(Path(folder.name) / "session")})
        env.start()
        self.addCleanup(env.stop)
        self.owner = member(1, enums.ChatMemberStatus.OWNER)
        self.target = member(2, enums.ChatMemberStatus.MEMBER)
        self.banned = member(2, enums.ChatMemberStatus.BANNED)
        self.app = NS(start=AsyncMock(), stop=AsyncMock(),
                      get_chat=AsyncMock(return_value=NS(id=-100123, title="Work", type=enums.ChatType.SUPERGROUP)),
                      get_users=AsyncMock(return_value=user(2)),
                      get_chat_member=AsyncMock(side_effect=[self.owner, self.target, self.banned]),
                      ban_chat_member=AsyncMock())

    def invoke(self, args):
        with patch("tgcli.cli.build_client", return_value=self.app):
            return CliRunner().invoke(main, args)

    def test_inspect_has_no_mutation_and_reports_operator_rights(self):
        result = self.invoke(["chat-member", "--", "-100123", "2"])
        self.assertEqual(result.exit_code, 0, result.output)
        record = json.loads(result.output)
        self.assertEqual(record["operator"]["status"], "owner")
        self.assertEqual(record["member"]["status"], "member")
        self.app.ban_chat_member.assert_not_awaited()
        self.app.stop.assert_awaited_once()

    def test_admin_list_is_read_only_and_filtered(self):
        async def admins(chat_id, filter):
            self.assertEqual(filter, enums.ChatMembersFilter.ADMINISTRATORS)
            yield self.owner
        self.app.get_chat_members = admins
        result = self.invoke(["chat-admins", "--", "-100123"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(json.loads(result.output)["administrators"][0]["status"], "owner")
        self.app.ban_chat_member.assert_not_awaited()

    def test_requires_explicit_yes_without_connecting(self):
        result = self.invoke(["ban-member", "--", "-100123", "2"])
        self.assertEqual(result.exit_code, 1)
        self.app.start.assert_not_awaited()

    def test_owner_can_ban_and_readback_confirms(self):
        result = self.invoke(["ban-member", "--yes", "--", "-100123", "2"])
        self.assertEqual(result.exit_code, 0, result.output)
        record = json.loads(result.output)
        self.assertTrue(record["changed"])
        self.assertTrue(record["rejoin_blocked"])
        self.app.ban_chat_member.assert_awaited_once_with(-100123, 2)

    def test_unprivileged_operator_cannot_ban(self):
        self.app.get_chat_member.side_effect = [member(1, enums.ChatMemberStatus.ADMINISTRATOR), self.target]
        result = self.invoke(["ban-member", "--yes", "--", "-100123", "2"])
        self.assertEqual(result.exit_code, 1)
        self.assertIn("lacks permission", result.output)
        self.app.ban_chat_member.assert_not_awaited()

    def test_cannot_remove_an_administrator(self):
        self.app.get_chat_member.side_effect = [self.owner, member(2, enums.ChatMemberStatus.ADMINISTRATOR)]
        result = self.invoke(["ban-member", "--yes", "--", "-100123", "2"])
        self.assertEqual(result.exit_code, 1)
        self.assertIn("demotion", result.output)
        self.app.ban_chat_member.assert_not_awaited()

    def test_wrong_resolved_user_id_never_mutates(self):
        self.app.get_users.return_value = user(3)
        result = self.invoke(["ban-member", "--yes", "--", "-100123", "2"])
        self.assertEqual(result.exit_code, 1)
        self.assertIn("does not match", result.output)
        self.app.ban_chat_member.assert_not_awaited()

    def test_self_removal_is_refused(self):
        self.app.get_users.return_value = user(1)
        result = self.invoke(["ban-member", "--yes", "--", "-100123", "1"])
        self.assertEqual(result.exit_code, 1)
        self.assertIn("remove the operator", result.output)
        self.app.ban_chat_member.assert_not_awaited()

    def test_absent_member_is_a_noop(self):
        self.app.get_chat_member.side_effect = [self.owner, UserNotParticipant()]
        result = self.invoke(["ban-member", "--yes", "--", "-100123", "2"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertFalse(json.loads(result.output)["changed"])
        self.app.ban_chat_member.assert_not_awaited()

    def test_readback_failure_does_not_claim_success(self):
        self.app.get_chat_member.side_effect = [self.owner, self.target, self.target]
        result = self.invoke(["ban-member", "--yes", "--", "-100123", "2"])
        self.assertEqual(result.exit_code, 1)
        self.assertIn("inspect before retrying", result.output)
        self.app.ban_chat_member.assert_awaited_once()

    def test_basic_group_removal_does_not_claim_rejoin_block(self):
        self.app.get_chat.return_value.type = enums.ChatType.GROUP
        self.app.get_chat_member.side_effect = [self.owner, self.target, UserNotParticipant()]
        result = self.invoke(["ban-member", "--yes", "--", "-100123", "2"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertFalse(json.loads(result.output)["rejoin_blocked"])

    def test_forum_supergroup_removal_reports_rejoin_block(self):
        self.app.get_chat.return_value.type = enums.ChatType.FORUM
        result = self.invoke(["ban-member", "--yes", "--", "-100123", "2"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertTrue(json.loads(result.output)["rejoin_blocked"])


if __name__ == "__main__":
    unittest.main()
