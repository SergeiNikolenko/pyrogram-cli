import unittest
from datetime import datetime
from types import SimpleNamespace

from pyrogram import enums

from tgcli.records import message_record


class RecordTests(unittest.TestCase):
    def test_anonymous_sender_forwards_replies_and_edits_have_stable_ids(self):
        msg = SimpleNamespace(id=8, chat=SimpleNamespace(id=-1001, title="Discussion"),
                              sender_chat=SimpleNamespace(id=-1002, title="Authors"),
                              forward_from=SimpleNamespace(id=4, first_name="Original", username="original"),
                              forward_from_message_id=3, reply_to_message_id=7,
                              reply_to_top_message_id=5, edit_date=datetime(2026, 10, 1),
                              text="example")
        rec = message_record(msg)
        self.assertEqual(rec["from_id"], -1002)
        self.assertEqual(rec["author"]["name"], "Authors")
        self.assertEqual(rec["forward"]["author"]["id"], 4)
        self.assertEqual(rec["reply_to_chat_id"], -1001)
        self.assertEqual(rec["reply_to_top_message_id"], 5)
        self.assertEqual(rec["edit_date"], "2026-10-01T00:00:00")

    def test_first_topic_reply_and_cross_chat_reply_preserve_raw_header(self):
        app = SimpleNamespace(reply_headers={(-1001, 8): {"reply_to_message_id": 5,
                              "reply_to_top_message_id": None, "is_topic_message": True,
                              "reply_to_chat_id": -1009}})
        rec = message_record(SimpleNamespace(id=8), -1001, app)
        self.assertEqual(rec["reply_to_top_message_id"], 5)
        self.assertEqual(rec["reply_to_chat_id"], -1009)
        self.assertTrue(rec["is_topic_message"])

    def test_utf16_url_offsets_after_emoji(self):
        msg = SimpleNamespace(id=1, text="😀 https://example.org", entities=[
            SimpleNamespace(type=enums.MessageEntityType.URL, offset=3, length=19, url=None)])
        self.assertEqual(message_record(msg)["links"], ["https://example.org"])

    def test_hidden_forward_author_does_not_acquire_a_fabricated_id(self):
        rec = message_record(SimpleNamespace(id=1, forward_sender_name="Hidden"))
        self.assertEqual(rec["fwd_from"], "Hidden")
        self.assertIsNone(rec["forward"]["author"])
