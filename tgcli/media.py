"""Attachment metadata and downloads shared by the read commands."""

import mimetypes
import os
import re
import tempfile
from pathlib import Path

import click


MEDIA_TYPES = ("photo", "document", "video", "animation", "audio", "voice",
               "video_note", "sticker", "new_chat_photo")
RICH_BLOCK_MEDIA = (
    ("photo", "photo"),
    ("video", "video"),
    ("animation", "animation"),
    ("audio", "audio"),
    ("voice", "voice_note"),
    ("document", "document"),
)


def _iter_rich_attachments(blocks):
    for block in blocks or []:
        for kind, attr in RICH_BLOCK_MEDIA:
            value = getattr(block, attr, None)
            if value is not None:
                yield kind, value
        if getattr(block, "blocks", None):
            yield from _iter_rich_attachments(block.blocks)
        for item in getattr(block, "items", None) or []:
            yield from _iter_rich_attachments(getattr(item, "blocks", None))


def _attachment_with_source(message):
    for kind in MEDIA_TYPES:
        value = getattr(message, kind, None)
        if value is not None:
            return kind, value, True
    rich = getattr(message, "rich_message", None)
    if rich is not None:
        for kind, value in _iter_rich_attachments(getattr(rich, "blocks", None)):
            return kind, value, False
    story = getattr(message, "story", None)
    if story is not None:
        for kind in ("photo", "video"):
            value = getattr(story, kind, None)
            if value is not None:
                return kind, value, False
    paid = getattr(message, "paid_media", None)
    if paid is not None:
        for item in getattr(paid, "media", None) or []:
            if getattr(item, "file_id", None):
                kind = "video" if getattr(item, "duration", None) is not None or (getattr(item, "mime_type", "") or "").startswith("video/") else "photo"
                return kind, item, False
    return None, None, False


def attachment(message):
    kind, value, _ = _attachment_with_source(message)
    return kind, value


def media_metadata(message):
    kind, value = attachment(message)
    media = getattr(message, "media", None)
    return {
        "media": getattr(media, "value", None) or kind,
        "media_group_id": getattr(message, "media_group_id", None),
        "file_name": getattr(value, "file_name", None),
        "mime_type": "image/jpeg" if kind in ("photo", "new_chat_photo")
                     else getattr(value, "mime_type", None),
        "file_size": getattr(value, "file_size", None),
        "width": getattr(value, "width", None),
        "height": getattr(value, "height", None),
    }


def download_name(message, chat_id):
    kind, value = attachment(message)
    if value is None:
        raise click.ClickException("Message has no downloadable attachment.")
    original = getattr(value, "file_name", None)
    if original:
        # Telegram filenames are untrusted; keep everything within the output dir.
        name = re.sub(r"[^\w.() -]", "_", original.replace("\\", "/").split("/")[-1])
        name = name.strip(" .")[:160] or "attachment"
    else:
        extension = {"photo": ".jpg", "new_chat_photo": ".jpg", "video": ".mp4",
                     "animation": ".mp4", "video_note": ".mp4", "voice": ".ogg",
                     "sticker": ".webp"}.get(kind)
        extension = extension or mimetypes.guess_extension(getattr(value, "mime_type", "") or "") or ".bin"
        name = kind + extension
    return f"{chat_id}_{message.id}_{name}"


async def download_attachment(app, message, destination):
    destination = Path(destination).expanduser().absolute()
    if destination.exists() or destination.is_symlink():
        raise click.ClickException(f"Output already exists: {destination}")
    _, value, top_level = _attachment_with_source(message)
    if value is None:
        raise click.ClickException("Message has no downloadable attachment.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    # Stream to disk, then publish a complete file without overwriting any path.
    with tempfile.TemporaryDirectory(prefix=".tgcli-", dir=destination.parent) as temp:
        target = message if top_level else value
        result = await app.download_media(target, file_name=str(Path(temp) / "attachment"))
        if result is None or not Path(result).is_file() or Path(result).stat().st_size == 0:
            raise click.ClickException("Attachment download failed.")
        try:
            os.link(result, destination)
        except FileExistsError:
            raise click.ClickException(f"Output already exists: {destination}") from None
    return {"downloaded_to": str(destination), "bytes": destination.stat().st_size}
