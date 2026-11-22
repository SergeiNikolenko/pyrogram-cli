"""Consistent message records for history, search, single reads and exports."""

from pyrogram import enums

from .media import media_metadata
from .peers import peer_record


def iso(value):
    return value.isoformat() if value is not None else None


def message_record(message, chat_id=None, app=None):
    chat = peer_record(getattr(message, "chat", None))
    author = peer_record(getattr(message, "from_user", None) or getattr(message, "sender_chat", None))
    forwarded = peer_record(getattr(message, "forward_from", None) or getattr(message, "forward_from_chat", None))
    chat_id = chat_id if chat_id is not None else (chat["id"] if chat else None)
    headers = getattr(app, "reply_headers", {}) if app is not None else {}
    reply = headers.get((chat_id, message.id), {})
    reply_id = reply.get("reply_to_message_id", getattr(message, "reply_to_message_id", None))
    thread_id = reply.get("reply_to_top_message_id", getattr(message, "reply_to_top_message_id", None))
    is_topic = reply.get("is_topic_message", getattr(message, "is_topic_message", None))
    if is_topic and thread_id is None:
        thread_id = reply_id
    entities = getattr(message, "entities", None) or getattr(message, "caption_entities", None) or []
    text = getattr(message, "text", None) or getattr(message, "caption", None) or ""
    links = []
    for entity in entities:
        url = getattr(entity, "url", None)
        if not url and getattr(entity, "type", None) == enums.MessageEntityType.URL:
            # Telegram offsets are measured in UTF-16 code units.
            url = text.encode("utf-16-le")[entity.offset * 2:(entity.offset + entity.length) * 2].decode("utf-16-le")
        if url:
            links.append(url)
    buttons = [
        {"text": button.text, "url": button.url}
        for row in getattr(getattr(message, "reply_markup", None), "inline_keyboard", []) or []
        for button in row if getattr(button, "url", None)
    ]
    return {
        "id": message.id, "chat_id": chat_id, "chat": chat,
        "date": iso(getattr(message, "date", None)), "edit_date": iso(getattr(message, "edit_date", None)),
        "from_me": bool(getattr(getattr(message, "from_user", None), "is_self", False) or
                        getattr(message, "outgoing", False)),
        "from": author["name"] if author else None, "from_id": author["id"] if author else None,
        "author": author, "author_signature": getattr(message, "author_signature", None),
        "fwd_from": forwarded["name"] if forwarded else getattr(message, "forward_sender_name", None),
        "forward": {"author": forwarded, "hidden_name": getattr(message, "forward_sender_name", None),
                    "message_id": getattr(message, "forward_from_message_id", None),
                    "date": iso(getattr(message, "forward_date", None))},
        "reply_to_message_id": reply_id,
        "reply_to_chat_id": reply.get("reply_to_chat_id", chat_id if reply_id else None),
        "reply_to_top_message_id": thread_id, "is_topic_message": is_topic,
        "text": text, **media_metadata(message), "links": links, "buttons": buttons,
    }
