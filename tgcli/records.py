"""Consistent message records for history, search, single reads and exports."""

from pyrogram import enums

from .media import media_metadata
from .peers import peer_record


def iso(value):
    return value.isoformat() if value is not None else None


def _dedupe(items):
    seen = set()
    result = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            result.append(item)
    return result


def _extract_entity_links(text, entities):
    links = []
    for entity in entities or []:
        url = getattr(entity, "url", None)
        if not url and getattr(entity, "type", None) == enums.MessageEntityType.URL:
            # Telegram offsets are measured in UTF-16 code units.
            url = text.encode("utf-16-le")[entity.offset * 2:(entity.offset + entity.length) * 2].decode("utf-16-le")
        if url:
            links.append(url)
    return links


def _rich_text_plain(node, links, buttons):
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    if isinstance(node, (list, tuple)):
        return "".join(_rich_text_plain(item, links, buttons) for item in node)
    button = getattr(node, "button", None)
    if button is not None:
        label = _rich_text_plain(getattr(button, "text", None), links, buttons)
        url = getattr(button, "url", None)
        if url:
            buttons.append({"text": label, "url": url})
        return label
    url = getattr(node, "url", None)
    if url:
        links.append(url)
    if hasattr(node, "text"):
        return _rich_text_plain(node.text, links, buttons)
    if hasattr(node, "expression"):
        return _rich_text_plain(node.expression, links, buttons)
    if hasattr(node, "alternative_text"):
        return _rich_text_plain(node.alternative_text, links, buttons)
    return ""


def _rich_caption_parts(caption, links, buttons):
    if caption is None:
        return []
    parts = []
    for attr in ("text", "credit"):
        value = _rich_text_plain(getattr(caption, attr, None), links, buttons).strip()
        if value:
            parts.append(value)
    return parts


def _rich_blocks_parts(blocks, links, buttons):
    parts = []
    for block in blocks or []:
        block_buttons = getattr(block, "buttons", None)
        if block_buttons is not None:
            for btn in block_buttons:
                url = getattr(btn, "url", None)
                if url:
                    label = _rich_text_plain(getattr(btn, "text", None), links, buttons)
                    buttons.append({"text": label, "url": url})
            continue
        items = getattr(block, "items", None)
        if items is not None:
            lines = []
            for item in items:
                if getattr(item, "has_checkbox", False):
                    prefix = "[x] " if getattr(item, "is_checked", False) else "[ ] "
                else:
                    label = (getattr(item, "label", None) or "").strip()
                    prefix = f"{label} " if label else "- "
                body = "\n".join(_rich_blocks_parts(getattr(item, "blocks", None), links, buttons)).strip()
                if body:
                    lines.append(prefix + body)
            if lines:
                parts.append("\n".join(lines))
            continue
        cells = getattr(block, "cells", None)
        if cells is not None:
            rows = []
            for row in cells:
                row_text = " | ".join(_rich_text_plain(getattr(cell, "text", None), links, buttons).strip() for cell in row)
                if row_text.strip(" |-"):
                    rows.append(row_text)
            caption_text = _rich_text_plain(getattr(block, "caption", None), links, buttons).strip()
            if caption_text:
                rows.append(caption_text)
            if rows:
                parts.append("\n".join(rows))
            continue
        summary = _rich_text_plain(getattr(block, "summary", None), links, buttons).strip()
        if summary:
            parts.append(summary)
        nested = getattr(block, "blocks", None)
        if nested is not None:
            parts.extend(_rich_blocks_parts(nested, links, buttons))
            credit = _rich_text_plain(getattr(block, "credit", None), links, buttons).strip()
            if credit:
                parts.append(credit)
            parts.extend(_rich_caption_parts(getattr(block, "caption", None), links, buttons))
            continue
        if hasattr(block, "text"):
            value = _rich_text_plain(block.text, links, buttons).strip()
            credit = _rich_text_plain(getattr(block, "credit", None), links, buttons).strip()
            if value and credit:
                parts.append(f"{value}\n— {credit}")
            elif value:
                parts.append(value)
            elif credit:
                parts.append(credit)
            continue
        if hasattr(block, "expression"):
            expr = _rich_text_plain(block.expression, links, buttons).strip()
            if expr:
                parts.append(expr)
            continue
        if getattr(block, "caption", None) is not None:
            parts.extend(_rich_caption_parts(block.caption, links, buttons))
    return parts


def _extract_rich_message(rich_message):
    links = []
    buttons = []
    parts = _rich_blocks_parts(getattr(rich_message, "blocks", None), links, buttons)
    return "\n\n".join(parts), links, buttons


def _plain_formatted(value):
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return str(getattr(value, "text", "") or "")


def _extract_structured_fallback(message):
    checklist = getattr(message, "checklist", None)
    if checklist is not None:
        lines = []
        links = []
        title = _plain_formatted(getattr(checklist, "title", None)).strip()
        if title:
            lines.append(title)
            links.extend(_extract_entity_links(title, getattr(checklist, "entities", None)))
        for task in getattr(checklist, "tasks", None) or []:
            task_text = _plain_formatted(getattr(task, "text", None)).strip()
            if task_text:
                mark = "[x]" if getattr(task, "completed_by", None) or getattr(task, "completion_date", None) else "[ ]"
                lines.append(f"{mark} {task_text}")
                links.extend(_extract_entity_links(task_text, getattr(task, "entities", None)))
        return "\n".join(lines), links
    poll = getattr(message, "poll", None)
    if poll is not None:
        lines = []
        question = _plain_formatted(getattr(poll, "question", None)).strip()
        if question:
            lines.append(question)
        description = _plain_formatted(getattr(poll, "description", None)).strip()
        if description:
            lines.append(description)
        for option in getattr(poll, "options", None) or []:
            opt_text = _plain_formatted(getattr(option, "text", None)).strip()
            if opt_text:
                lines.append(f"- {opt_text}")
        return "\n".join(lines), []
    story = getattr(message, "story", None)
    if story is not None:
        caption = getattr(story, "caption", None) or ""
        return caption, _extract_entity_links(caption, getattr(story, "caption_entities", None))
    return "", []


def _forward_fields(message):
    if hasattr(message, "forward_origin"):
        origin = message.forward_origin
        forwarded_peer = (
            getattr(origin, "sender_user", None)
            or getattr(origin, "chat", None)
            or getattr(origin, "sender_chat", None)
        )
        return (
            peer_record(forwarded_peer),
            getattr(origin, "sender_user_name", None),
            getattr(origin, "message_id", None),
            getattr(origin, "date", None),
        )
    forwarded_peer = getattr(message, "forward_from", None) or getattr(message, "forward_from_chat", None)
    return (
        peer_record(forwarded_peer),
        getattr(message, "forward_sender_name", None),
        getattr(message, "forward_from_message_id", None),
        getattr(message, "forward_date", None),
    )


def message_record(message, chat_id=None, app=None):
    chat = peer_record(getattr(message, "chat", None))
    author = peer_record(getattr(message, "from_user", None) or getattr(message, "sender_chat", None))
    forwarded, hidden_name, forward_message_id, forward_date = _forward_fields(message)
    chat_id = chat_id if chat_id is not None else (chat["id"] if chat else None)
    headers = getattr(app, "reply_headers", {}) if app is not None else {}
    reply = headers.get((chat_id, message.id), {})
    reply_id = reply.get("reply_to_message_id", getattr(message, "reply_to_message_id", None))
    thread_id = reply.get("reply_to_top_message_id", getattr(message, "reply_to_top_message_id", None))
    is_topic = reply.get(
        "is_topic_message",
        getattr(message, "is_topic_message", getattr(message, "topic_message", None)),
    )
    if is_topic and thread_id is None:
        thread_id = reply_id or getattr(message, "message_thread_id", None)
    entities = getattr(message, "entities", None) or getattr(message, "caption_entities", None) or []
    text = getattr(message, "text", None) or getattr(message, "caption", None) or ""
    links = _extract_entity_links(text, entities)
    buttons = [
        {"text": button.text, "url": button.url}
        for row in getattr(getattr(message, "reply_markup", None), "inline_keyboard", []) or []
        for button in row if getattr(button, "url", None)
    ]
    rich = getattr(message, "rich_message", None)
    if not text and rich is not None:
        rich_text, rich_links, rich_buttons = _extract_rich_message(rich)
        text = rich_text
        links.extend(rich_links)
        buttons.extend(rich_buttons)
    elif not text:
        fallback_text, fallback_links = _extract_structured_fallback(message)
        text = fallback_text
        links.extend(fallback_links)
    web_page = getattr(message, "web_page", None)
    if web_page is not None and getattr(web_page, "url", None):
        links.append(web_page.url)
    links = _dedupe(links)
    return {
        "id": message.id, "chat_id": chat_id, "chat": chat,
        "date": iso(getattr(message, "date", None)), "edit_date": iso(getattr(message, "edit_date", None)),
        "from_me": bool(getattr(getattr(message, "from_user", None), "is_self", False) or
                        getattr(message, "outgoing", False)),
        "from": author["name"] if author else None, "from_id": author["id"] if author else None,
        "author": author, "author_signature": getattr(message, "author_signature", None),
        "fwd_from": forwarded["name"] if forwarded else hidden_name,
        "forward": {"author": forwarded, "hidden_name": hidden_name,
                    "message_id": forward_message_id,
                    "date": iso(forward_date)},
        "reply_to_message_id": reply_id,
        "reply_to_chat_id": reply.get("reply_to_chat_id", chat_id if reply_id else None),
        "reply_to_top_message_id": thread_id, "is_topic_message": is_topic,
        "text": text, **media_metadata(message), "links": links, "buttons": buttons,
    }
