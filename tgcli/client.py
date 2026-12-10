"""Session bootstrap: load credentials from env / .env and build a Pyrogram Client."""

import os
from pathlib import Path
from urllib.parse import urlsplit, unquote

from dotenv import load_dotenv
from pyrogram import Client, raw, utils

from .peers import peer_record


class ConfigError(RuntimeError):
    pass


def _load_env() -> None:
    """Load .env from cwd, then from home dir (later wins only if not set)."""
    load_dotenv(Path.cwd() / ".env")
    load_dotenv(Path.home() / ".tgcli.env")


def load_config() -> dict:
    _load_env()

    api_id = os.getenv("TGCLI_API_ID") or os.getenv("API_ID")
    api_hash = os.getenv("TGCLI_API_HASH") or os.getenv("API_HASH")
    session = os.getenv("TGCLI_SESSION") or os.getenv("SESSION") or "tgcli_session"

    if not api_id or not api_hash:
        raise ConfigError(
            "Missing credentials. Set TGCLI_API_ID and TGCLI_API_HASH "
            "(get them at https://my.telegram.org/apps) or put them in .env"
        )

    try:
        api_id = int(api_id)
    except (TypeError, ValueError):
        raise ConfigError("TGCLI_API_ID must be an integer")

    return {"api_id": api_id, "api_hash": api_hash, "session": str(session)}


class TelegramClient(Client):
    async def invoke(self, query, *args, **kwargs):
        # High-level Pyrogram methods otherwise sleep for up to 60s on FloodWait,
        # holding the shared session. Report it immediately and release the lock.
        kwargs["sleep_threshold"] = 0
        response = await super().invoke(query, *args, **kwargs)
        if not hasattr(self, "reply_headers"):
            self.reply_headers = {}
        for message in getattr(response, "messages", []) or []:
            header = getattr(message, "reply_to", None)
            peer = getattr(message, "peer_id", None)
            if isinstance(header, raw.types.MessageReplyHeader) and peer:
                self.reply_headers[(utils.get_peer_id(peer), message.id)] = {
                    "reply_to_message_id": header.reply_to_msg_id,
                    "reply_to_top_message_id": header.reply_to_top_id,
                    "is_topic_message": bool(header.forum_topic),
                    "reply_to_chat_id": utils.get_peer_id(header.reply_to_peer_id or peer),
                }
        # Export creates a new client per batch; other reads keep a bounded cache.
        while len(self.reply_headers) > 1000:
            del self.reply_headers[next(iter(self.reply_headers))]
        return response


def build_client() -> Client:
    cfg = load_config()
    proxy = None
    proxy_url = os.getenv("TGCLI_PROXY")
    if proxy_url:
        try:
            parsed = urlsplit(proxy_url)
            if parsed.scheme not in {"socks5", "socks4", "http"} or not parsed.hostname or not parsed.port:
                raise ValueError()
            proxy = {"scheme": parsed.scheme, "hostname": parsed.hostname, "port": parsed.port}
            if parsed.username is not None:
                proxy["username"] = unquote(parsed.username)
            if parsed.password is not None:
                proxy["password"] = unquote(parsed.password)
        except ValueError:
            raise ConfigError("TGCLI_PROXY must be a socks5, socks4 or http URL with host and port") from None
    return TelegramClient(
        cfg["session"],
        api_id=cfg["api_id"],
        api_hash=cfg["api_hash"],
        workdir=str(Path.cwd()),
        in_memory=False,
        no_updates=True,
        sleep_threshold=0,
        fetch_replies=False,
        fetch_topics=False,
        fetch_stickers=False,
        proxy=proxy,
    )


def fmt_peer(peer) -> str:
    """Display name and username together; never hide a person's real name."""
    if peer is None:
        return "?"
    record = peer_record(peer)
    username = record["username"]
    return record["name"] + (f" (@{username})" if username and record["name"] != f"@{username}" else "")
