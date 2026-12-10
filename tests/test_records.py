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

    def test_kurigram_forward_origin_and_topic_message_avoid_deprecated_attrs(self):
        class KurigramMessage:
            id = 12
            text = "forwarded"
            topic_message = True
            message_thread_id = 42
            forward_origin = SimpleNamespace(
                chat=SimpleNamespace(id=-10099, title="Source Channel", username="src"),
                message_id=77,
                date=datetime(2026, 11, 20, 11, 45, 28),
            )

            @property
            def forward_from(self):
                raise AssertionError("deprecated forward_from should not be accessed")

        rec = message_record(KurigramMessage(), chat_id=-1001)
        self.assertEqual(rec["fwd_from"], "Source Channel")
        self.assertEqual(rec["forward"]["author"]["id"], -10099)
        self.assertEqual(rec["forward"]["message_id"], 77)
        self.assertEqual(rec["forward"]["date"], "2026-11-20T11:45:28")
        self.assertTrue(rec["is_topic_message"])
        self.assertEqual(rec["reply_to_top_message_id"], 42)

    def test_rich_message_extracts_text_links_buttons_and_media(self):
        video = SimpleNamespace(file_name="demo.mp4", mime_type="video/mp4", file_size=48221, width=1060, height=606)
        rich = SimpleNamespace(blocks=[
            SimpleNamespace(video=video, caption=SimpleNamespace(text="", credit="")),
            SimpleNamespace(text="Intro paragraph."),
            SimpleNamespace(items=[
                SimpleNamespace(label="1.", has_checkbox=False, is_checked=False, blocks=[SimpleNamespace(text="First step")]),
                SimpleNamespace(label="", has_checkbox=True, is_checked=True, blocks=[SimpleNamespace(text="Done item")]),
            ]),
            SimpleNamespace(text=["See ", SimpleNamespace(text="repo", url="https://github.com/example/repo")]),
            SimpleNamespace(buttons=[SimpleNamespace(text="Open", url="https://example.org")]),
        ])
        msg = SimpleNamespace(id=4493, text=None, caption=None, media=None, rich_message=rich)
        rec = message_record(msg, chat_id=-1001)
        self.assertIn("Intro paragraph.", rec["text"])
        self.assertIn("1. First step", rec["text"])
        self.assertIn("[x] Done item", rec["text"])
        self.assertIn("See repo", rec["text"])
        self.assertEqual(rec["media"], "video")
        self.assertEqual(rec["file_name"], "demo.mp4")
        self.assertEqual(rec["width"], 1060)
        self.assertEqual(rec["links"], ["https://github.com/example/repo"])
        self.assertEqual(rec["buttons"], [{"text": "Open", "url": "https://example.org"}])

    def test_checklist_poll_and_webpage_url_are_preserved(self):
        checklist_msg = SimpleNamespace(
            id=20,
            media=enums.MessageMediaType.CHECKLIST,
            checklist=SimpleNamespace(
                title="Release",
                entities=[],
                tasks=[
                    SimpleNamespace(text="Build", completed_by=SimpleNamespace(id=1), entities=[]),
                    SimpleNamespace(text="Ship", completed_by=None, entities=[]),
                ],
            ),
        )
        rec = message_record(checklist_msg)
        self.assertEqual(rec["media"], "checklist")
        self.assertEqual(rec["text"], "Release\n[x] Build\n[ ] Ship")

        poll_msg = SimpleNamespace(
            id=21,
            media=enums.MessageMediaType.POLL,
            poll=SimpleNamespace(
                question=SimpleNamespace(text="Best language?"),
                description=None,
                options=[SimpleNamespace(text=SimpleNamespace(text="Python")), SimpleNamespace(text="Rust")],
            ),
        )
        poll_rec = message_record(poll_msg)
        self.assertEqual(poll_rec["text"], "Best language?\n- Python\n- Rust")

        web_msg = SimpleNamespace(
            id=22,
            text="Read this",
            media=enums.MessageMediaType.WEB_PAGE,
            web_page=SimpleNamespace(url="https://example.com/article"),
        )
        self.assertEqual(message_record(web_msg)["links"], ["https://example.com/article"])
