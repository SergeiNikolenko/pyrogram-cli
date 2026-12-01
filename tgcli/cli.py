"""tgcli commands — one tool for your own Telegram account.

Everything here acts as *you* (the account owner): it can read your dialogs,
search your history, send messages/files from your account and export chats.
Treat this tool like a key to your account — keep the session file secret.
"""

import asyncio
import fcntl
import json
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import click
from pyrogram import enums, raw, utils
from pyrogram.errors import FloodWait, RPCError, SessionPasswordNeeded, UserNotParticipant

from .client import ConfigError, build_client, fmt_peer
from .media import download_attachment, download_name
from .peers import PeerStore, matches, peer_record, resolve_chat, sync_peers
from .records import message_record
from .session import session_lock


def _run(coro):
    try:
        asyncio.run(coro)
    except FloodWait as e:
        click.secho(f"FLOOD_WAIT: try again in {e.value}s", fg="yellow", err=True)
        sys.exit(2)
    except KeyboardInterrupt:
        click.secho("aborted", fg="yellow", err=True)
        sys.exit(130)
    except (ConfigError, RPCError, OSError, ValueError) as e:
        raise click.ClickException(str(e)) from None


@asynccontextmanager
async def _connected():
    # Load config before acquiring the lock (build_client itself doesn't connect).
    app = build_client()
    async with session_lock():
        started = False
        try:
            await app.start()
            started = True
            yield app
        finally:
            pending_error = sys.exc_info()[0] is not None
            try:
                if started or getattr(app, "is_initialized", False):
                    await app.stop()
                elif getattr(app, "is_connected", False):
                    await app.disconnect()
            except Exception as error:
                if not pending_error:
                    raise
                click.echo(f"Client cleanup also failed: {error}", err=True)


def _remember(messages):
    peers = []
    for msg in messages:
        for key in ("chat", "from_user", "sender_chat"):
            peer = getattr(msg, key, None)
            if peer is not None:
                peers.append(peer)
        if hasattr(msg, "forward_origin"):
            origin = msg.forward_origin
            for key in ("sender_user", "chat", "sender_chat"):
                peer = getattr(origin, key, None)
                if peer is not None:
                    peers.append(peer)
        else:
            for key in ("forward_from", "forward_from_chat"):
                peer = getattr(msg, key, None)
                if peer is not None:
                    peers.append(peer)
    if peers:
        PeerStore().observe(peers)


def _print_message(record, as_json):
    if as_json:
        click.echo(json.dumps(record, ensure_ascii=False))
    else:
        media = f" [{record['media']}]" if record["media"] else ""
        click.echo(f"[{record['date']}] {record['chat_id']}/#{record['id']} "
                   f"{record['from'] or '?'}{media}: {record['text'][:200]}")


@click.group()
@click.version_option()
def main():
    """tgcli — work with your Telegram account from the terminal.

    Requires TGCLI_API_ID / TGCLI_API_HASH (my.telegram.org) and a session.
    Create one with `tgcli login` or reuse an existing Pyrogram session file.
    """


@main.group()
def peers():
    """Local address book: Telegram IDs, names, usernames and aliases."""


@peers.command("sync")
def peers_sync():
    """Refresh all dialog/contact metadata without reading chat history."""
    async def _sync():
        async with _connected() as app:
            click.echo(json.dumps(await sync_peers(app, PeerStore()), ensure_ascii=False))
    _run(_sync())


@peers.command("list")
@click.option("--query", "-q", default="", help="Match a name, username or alias.")
@click.option("--json", "as_json", is_flag=True)
def peers_list(query, as_json):
    """Read the local address book without connecting to Telegram."""
    for record in PeerStore().records():
        if query and not matches(record, query):
            continue
        if as_json:
            click.echo(json.dumps(record, ensure_ascii=False))
        else:
            username = f" (@{record['username']})" if record["username"] else ""
            aliases = f" [aliases: {', '.join(record['aliases'])}]" if record["aliases"] else ""
            click.echo(f"{record['id']} {record['name']}{username}{aliases}")


@peers.command("alias")
@click.argument("peer_id", type=int)
@click.argument("name")
@click.option("--remove", is_flag=True, help="Remove this manually assigned alias.")
def peers_alias(peer_id, name, remove):
    """Associate NAME with an existing Telegram ID (offline)."""
    PeerStore().alias(peer_id, name, remove=remove)
    click.echo(f"{'Removed' if remove else 'Stored'} alias {name!r} for {peer_id}")


def _member_record(member):
    if member is None:
        return {"status": "not_participant"}
    privileges = getattr(member, "privileges", None)
    return {"user": peer_record(member.user), "status": member.status.value,
            "can_restrict_members": bool(privileges and privileges.can_restrict_members),
            "can_promote_members": bool(privileges and getattr(privileges, "can_promote_members", False)),
            "can_be_edited": getattr(member, "can_be_edited", None)}


async def _get_member(app, chat_id, user_id):
    try:
        return await app.get_chat_member(chat_id, user_id)
    except UserNotParticipant:
        return None


async def _membership(app, chat, user_id):
    chat_id = await _resolve_chat(app, chat)
    info = await app.get_chat(chat_id)
    if info.type not in {enums.ChatType.GROUP, enums.ChatType.SUPERGROUP, enums.ChatType.FORUM}:
        raise click.ClickException("Chat must be a group or supergroup.")
    user = await app.get_users(user_id)
    if user.id != user_id:
        raise click.ClickException("Resolved user ID does not match the requested ID.")
    operator = await app.get_chat_member(chat_id, "me")
    member = await _get_member(app, chat_id, user_id)
    return info, user, operator, member


@main.command("chat-member")
@click.argument("chat")
@click.argument("user_id", type=click.IntRange(min=1))
def chat_member(chat, user_id):
    """Inspect exact USER_ID membership and the operator's rights in CHAT."""
    async def _inspect():
        async with _connected() as app:
            info, user, operator, member = await _membership(app, chat, user_id)
            click.echo(json.dumps({"chat": peer_record(info), "user": peer_record(user),
                                   "operator": _member_record(operator),
                                   "member": _member_record(member)}, ensure_ascii=False))
    _run(_inspect())


@main.command("chat-admins")
@click.argument("chat")
def chat_admins(chat):
    """List group administrators to identify who can manage membership."""
    async def _inspect():
        async with _connected() as app:
            chat_id = await _resolve_chat(app, chat)
            info = await app.get_chat(chat_id)
            if info.type not in {enums.ChatType.GROUP, enums.ChatType.SUPERGROUP, enums.ChatType.FORUM}:
                raise click.ClickException("Chat must be a group or supergroup.")
            admins = [_member_record(member) async for member in app.get_chat_members(
                chat_id, filter=enums.ChatMembersFilter.ADMINISTRATORS)]
            click.echo(json.dumps({"chat": peer_record(info), "administrators": admins}, ensure_ascii=False))
    _run(_inspect())


@main.command("ban-member")
@click.argument("chat")
@click.argument("user_id", type=click.IntRange(min=1))
@click.option("--yes", is_flag=True, help="Confirm removal of the exact numeric user ID.")
def ban_member(chat, user_id, yes):
    """Remove USER_ID; prevent rejoining supergroups. Never delete chat history."""
    if not yes:
        raise click.ClickException("Review chat-member first, then pass --yes to remove this exact user ID.")

    async def _ban():
        async with _connected() as app:
            info, user, operator, member = await _membership(app, chat, user_id)
            if operator.user.id == user_id:
                raise click.ClickException("Refusing to remove the operator.")
            privileges = getattr(operator, "privileges", None)
            allowed = operator.status == enums.ChatMemberStatus.OWNER or (
                operator.status == enums.ChatMemberStatus.ADMINISTRATOR and
                privileges and privileges.can_restrict_members)
            if not allowed:
                raise click.ClickException("Operator lacks permission to restrict members.")
            result = {"chat": peer_record(info), "user": peer_record(user),
                      "before": _member_record(member), "changed": False}
            if member is None or member.status in {enums.ChatMemberStatus.LEFT, enums.ChatMemberStatus.BANNED}:
                result["after"] = _member_record(member)
            else:
                if member.status in {enums.ChatMemberStatus.OWNER, enums.ChatMemberStatus.ADMINISTRATOR}:
                    raise click.ClickException("Refusing to remove an owner or administrator; demotion requires separate action.")
                await app.ban_chat_member(info.id, user_id)
                after = await _get_member(app, info.id, user_id)
                result.update(changed=True, after=_member_record(after))
                expected = after is None or after.status in {enums.ChatMemberStatus.LEFT, enums.ChatMemberStatus.BANNED}
                if not expected:
                    click.echo(json.dumps(result, ensure_ascii=False))
                    raise click.ClickException("Removal submitted, but membership verification did not confirm it; inspect before retrying.")
            result["rejoin_blocked"] = (info.type in {enums.ChatType.SUPERGROUP, enums.ChatType.FORUM} and
                                       result["after"]["status"] == enums.ChatMemberStatus.BANNED.value)
            click.echo(json.dumps(result, ensure_ascii=False))
    _run(_ban())


@main.command()
@click.argument("chat")
def resolve(chat):
    """Resolve a name, alias or username to one unambiguous Telegram ID."""
    async def _resolve():
        async with _connected() as app:
            chat_id = await _resolve_chat(app, chat)
            click.echo(json.dumps({"chat_id": chat_id}, ensure_ascii=False))
    _run(_resolve())


@main.command()
def login():
    """Create a new session interactively (code goes to your Telegram/SMS)."""
    from pyrogram import Client

    from .client import load_config

    cfg = load_config()
    phone = click.prompt("Phone number (international format)")

    async def _login():
        app = Client(cfg["session"], api_id=cfg["api_id"], api_hash=cfg["api_hash"])
        async with session_lock():
            await app.connect()
            try:
                sent = await app.send_code(phone)
                click.echo(
                    f"Code sent (type={sent.type}, timeout={sent.timeout}s). "
                    "Check your Telegram app."
                )
                code = click.prompt("Enter the code", type=str)
                try:
                    await app.sign_in(phone, sent.phone_code_hash, code)
                except SessionPasswordNeeded:
                    password = click.prompt("2FA password required", hide_input=True, type=str)
                    await app.check_password(password)
                me = await app.get_me()
                click.echo(f"Logged in as {fmt_peer(me)} (id={me.id})")
            finally:
                await app.disconnect()

    _run(_login())


@main.command()
def me():
    """Show who the session belongs to."""
    async def _me():
        async with _connected() as app:
            me = await app.get_me()
            click.echo(f"id:        {me.id}")
            click.echo(f"name:      {me.first_name} {me.last_name or ''}".rstrip())
            click.echo(f"username:  @{me.username}" if me.username else "username:  (none)")
            click.echo(f"is_bot:    {me.is_bot}")

    _run(_me())


def _input_peer_id(peer):
    """InputPeer* -> the signed id that `dialogs` prints."""
    if isinstance(peer, raw.types.InputPeerUser):
        return peer.user_id
    if isinstance(peer, raw.types.InputPeerChat):
        return -peer.chat_id
    if isinstance(peer, raw.types.InputPeerChannel):
        return -1000000000000 - peer.channel_id
    return None


# Auto-rules a folder can carry on top of its explicit peer list.
AUTO_FLAGS = ("contacts", "non_contacts", "groups", "broadcasts", "bots",
              "exclude_muted", "exclude_read", "exclude_archived")


@main.command()
@click.option("--peers", "-p", "with_peers", is_flag=True,
              help="List each folder's peers with names.")
@click.option("--json", "as_json", is_flag=True, help="Output as JSON lines.")
def folders(with_peers, as_json):
    """List chat folders: auto-rules, peer counts and (with -p) the peers."""
    async def _folders():
        async with _connected() as app:
            res = await app.invoke(raw.functions.messages.GetDialogFilters())
            names = {}
            if with_peers:
                # One dialogs pass, not get_chat() per peer: that hits FLOOD_WAIT fast.
                async for d in app.get_dialogs():
                    names[d.chat.id] = fmt_peer(d.chat)
            for f in getattr(res, "filters", res):
                title = getattr(f, "title", None)
                if title is None:  # DialogFilterDefault has no title
                    continue
                name = title.text if hasattr(title, "text") else str(title)
                peers = [
                    _input_peer_id(p)
                    for p in list(getattr(f, "pinned_peers", []))
                    + list(getattr(f, "include_peers", []))
                ]
                peers = [p for p in peers if p is not None]
                flags = [n for n in AUTO_FLAGS if getattr(f, n, False)]
                excluded = len(getattr(f, "exclude_peers", []) or [])
                if as_json:
                    payload = {"name": name, "peers": peers, "flags": flags,
                               "excluded": excluded}
                    if with_peers:
                        payload["names"] = {str(p): names[p]
                                            for p in peers if p in names}
                    click.echo(json.dumps(payload, ensure_ascii=False))
                else:
                    extra = f" [{','.join(flags)}]" if flags else ""
                    if excluded:
                        extra += f" -{excluded} excluded"
                    click.echo(f"{name:<20} {len(peers)} peers{extra}")
                    for p in peers if with_peers else []:
                        click.echo(f"  {p:<15} {names.get(p, '(not in dialogs)')}")

    _run(_folders())


@main.command()
@click.option("--query", "-q", help="Filter dialogs by name/username (case-insensitive).")
@click.option("--limit", "-n", type=click.IntRange(min=0), default=50, show_default=True,
              help="Max matching dialogs; 0 means all.")
@click.option("--all", "all_dialogs", is_flag=True, help="List every dialog.")
@click.option("--json", "as_json", is_flag=True, help="Output as JSON lines.")
def dialogs(query, limit, all_dialogs, as_json):
    """List your recent dialogs."""
    async def _dialogs():
        async with _connected() as app:
            archived_ids = set()
            off_date, off_id, off_peer = 0, 0, raw.types.InputPeerEmpty()
            while True:  # GetDialogs caps a response at 100, so page through
                page = await app.invoke(raw.functions.messages.GetDialogs(
                    offset_date=off_date, offset_id=off_id, offset_peer=off_peer,
                    limit=100, hash=0, folder_id=1))
                if not page.dialogs:
                    break
                archived_ids |= {utils.get_peer_id(x.peer) for x in page.dialogs}
                if len(page.dialogs) < 100 or not page.messages:
                    break
                last = page.messages[-1]
                off_date, off_id = last.date, last.id
                off_peer = await app.resolve_peer(utils.get_peer_id(last.peer_id))
            found = 0
            observed = []
            async for d in app.get_dialogs(limit=0 if query or all_dialogs else limit):
                chat = d.chat
                observed.append(chat)
                name = fmt_peer(chat)
                record = peer_record(chat)
                if query and not matches(record, query):
                    continue
                if as_json:
                    click.echo(
                        json.dumps(
                            {
                                **record,
                                "display": name,
                                "archived": chat.id in archived_ids,
                                "unread": d.unread_messages_count,
                                "unread_mentions": d.unread_mentions_count,
                                "unread_mark": d.unread_mark,
                                "pinned": d.is_pinned,
                                "last_date": (
                                    d.top_message.date.isoformat()
                                    if d.top_message and d.top_message.date
                                    else None
                                ),
                                "last_outgoing": (
                                    bool(d.top_message.outgoing) if d.top_message else None
                                ),
                            },
                            ensure_ascii=False,
                        )
                    )
                else:
                    t = str(chat.type).split(".")[-1]
                    click.echo(f"{chat.id:<15} {t:<8} {name}")
                found += 1
                if limit and not all_dialogs and found >= limit:
                    break
            PeerStore().observe(observed, dialogs=True)

    _run(_dialogs())


@main.command()
@click.argument("query")
@click.option("--limit", "-n", type=click.IntRange(min=1, max=10000), default=20, show_default=True)
@click.option("--chat", "chats", multiple=True, help="Search only this chat; repeat for several chats.")
@click.option("--json", "as_json", is_flag=True, help="Output complete message records as JSON lines.")
def search(query, limit, chats, as_json):
    """Search all Telegram chats server-side, or specified --chat targets."""
    async def _search():
        found = 0
        failed = []
        async with _connected() as app:
            if not chats:
                async for msg in app.search_global(query, limit=limit):
                    _remember([msg])
                    _print_message(message_record(msg, app=app), as_json)
                    found += 1
            else:
                ids = list(dict.fromkeys([await _resolve_chat(app, chat) for chat in chats]))
                for chat_id in ids:
                    if found >= limit:
                        break
                    try:
                        async for msg in app.search_messages(chat_id, query, limit=limit - found):
                            _remember([msg])
                            _print_message(message_record(msg, chat_id, app), as_json)
                            found += 1
                    except FloodWait:
                        raise
                    except RPCError as error:
                        failed.append(chat_id)
                        click.echo(f"Search failed in chat {chat_id}: {error}", err=True)
        click.echo(f"{found} result(s)" + (f"; incomplete: {len(failed)} chat(s) failed" if failed else ""), err=True)
        if failed:
            raise click.ClickException("Search was incomplete; see chat errors above.")
    _run(_search())


async def _resolve_chat(app, target: str) -> int:
    return await resolve_chat(app, target)


async def _iter_history(app, chat_id, *, limit, offset_id=0):
    if offset_id == 1:
        return
    kwargs = {"limit": limit}
    if offset_id > 1:
        # Kurigram ignores deprecated offset_id and uses inclusive max_id.
        kwargs["max_id"] = offset_id - 1
    async for msg in app.get_chat_history(chat_id, **kwargs):
        yield msg


@main.command()
@click.argument("chat")
@click.argument("message_id", type=click.IntRange(min=1))
@click.option("--output", type=click.Path(dir_okay=False),
              help="Download this message's attachment to a new local file.")
def message(chat, message_id, output):
    """Read one message and optionally download its attachment (no sends)."""
    destination = Path(output).expanduser().absolute() if output else None
    if destination and (destination.exists() or destination.is_symlink()):
        raise click.ClickException("Output already exists; choose a new path.")

    async def _message():
        async with _connected() as app:
            chat_id = await _resolve_chat(app, chat)
            msg = await app.get_messages(chat_id, message_id)
            if not msg or msg.empty:
                raise click.ClickException("Message is unavailable.")
            _remember([msg])
            payload = message_record(msg, chat_id, app)
            if destination:
                payload.update(await download_attachment(app, msg, destination))
            click.echo(json.dumps(payload, ensure_ascii=False))

    _run(_message())


@main.command()
@click.argument("chat")
@click.argument("message_id", type=click.IntRange(min=1))
@click.option("--output", "-o", default="downloads", show_default=True,
              type=click.Path(file_okay=False), help="Destination directory.")
@click.option("--album", is_flag=True, help="Download every attachment in this message's album.")
def download(chat, message_id, output, album):
    """Download a photo/file or album by message ID. Output is JSON lines."""
    async def _download():
        async with _connected() as app:
            chat_id = await _resolve_chat(app, chat)
            msg = await app.get_messages(chat_id, message_id)
            if not msg or msg.empty:
                raise click.ClickException("Message is unavailable.")
            messages = await app.get_media_group(chat_id, message_id) if album and msg.media_group_id else [msg]
            for item in messages:
                destination = Path(output) / download_name(item, chat_id)
                result = await download_attachment(app, item, destination)
                _remember([item])
                click.echo(json.dumps({**message_record(item, chat_id, app), **result}, ensure_ascii=False))

    _run(_download())


@main.command()
@click.argument("chat")
@click.option("--limit", "-n", type=click.IntRange(min=1), default=20,
              show_default=True, help="Max photos (not total messages).")
@click.option("--query", "-q", default="", help="Filter photo captions.")
@click.option("--offset", type=click.IntRange(min=0), default=0,
              help="Skip this many photo search results.")
@click.option("--download", "output", type=click.Path(file_okay=False),
              help="Download the listed photos to this directory.")
@click.option("--json", "as_json", is_flag=True, help="Output as JSON lines.")
def photos(chat, limit, query, offset, output, as_json):
    """List or download photos in CHAT, newest first (Telegram photo search)."""
    async def _photos():
        async with _connected() as app:
            chat_id = await _resolve_chat(app, chat)
            count = 0
            async for msg in app.search_messages(chat_id, query, offset=offset,
                                                 filter=enums.MessagesFilter.PHOTO, limit=limit):
                _remember([msg])
                payload = message_record(msg, chat_id, app)
                if output:
                    destination = Path(output) / download_name(msg, chat_id)
                    payload.update(await download_attachment(app, msg, destination))
                if as_json:
                    click.echo(json.dumps(payload, ensure_ascii=False))
                else:
                    click.echo(f"[{payload['date']}] #{msg.id} photo "
                               f"{payload['width']}x{payload['height']} {payload['text'][:200]}")
                    if output:
                        click.echo(f"  {payload['downloaded_to']}")
                count += 1
            click.echo(f"{count} photo(s)", err=True)

    _run(_photos())


@main.command()
@click.argument("chat")
@click.option("--limit", "-n", type=click.IntRange(min=1), default=30, show_default=True)
@click.option("--query", "-q", help="Only messages matching this query.")
@click.option("--offset-id", type=click.IntRange(min=0), default=0, help="Read messages older than this ID (without -q).")
@click.option("--json", "as_json", is_flag=True)
def history(chat, limit, query, offset_id, as_json):
    """Read history with authors, replies, threads, forwards and media metadata."""
    if query and offset_id:
        raise click.ClickException("--offset-id cannot be combined with --query.")
    async def _history():
        async with _connected() as app:
            chat_id = await _resolve_chat(app, chat)
            msgs = (app.search_messages(chat_id, query, limit=limit) if query else
                    _iter_history(app, chat_id, limit=limit, offset_id=offset_id))
            async for msg in msgs:
                _remember([msg])
                _print_message(message_record(msg, chat_id, app), as_json)
    _run(_history())


@main.command()
@click.argument("chat")
@click.argument("text")
def send(chat, text):
    """Send TEXT to CHAT from your account."""
    async def _send():
        async with _connected() as app:
            chat_id = await _resolve_chat(app, chat)
            m = await app.send_message(chat_id, text)
            click.echo(f"sent to {fmt_peer(m.chat)} (message_id={m.id})")

    _run(_send())


@main.command(name="send-file")
@click.argument("chat")
@click.argument("path", type=click.Path(exists=True))
@click.option("--caption", "-c", help="Optional caption.")
def send_file(chat, path, caption):
    """Send a FILE to CHAT from your account."""
    async def _send_file():
        async with _connected() as app:
            chat_id = await _resolve_chat(app, chat)
            m = await app.send_document(chat_id, path, caption=caption)
            click.echo(f"file sent to {fmt_peer(m.chat)} (message_id={m.id})")

    _run(_send_file())


@main.command()
@click.argument("chat")
@click.argument("message_ids", nargs=-1, type=int, required=True)
def delete(chat, message_ids):
    """Delete MESSAGE_IDS in CHAT for everyone."""
    async def _delete():
        async with _connected() as app:
            chat_id = await _resolve_chat(app, chat)
            n = await app.delete_messages(chat_id, list(message_ids))
            click.echo(f"deleted {n} of {len(message_ids)} messages")

    _run(_delete())


@main.command()
@click.option("--query", "-q", default="", help="Filter by real name or username.")
@click.option("--json", "as_json", is_flag=True)
def contacts(query, as_json):
    """List contacts with their names, usernames and IDs."""
    async def _contacts():
        async with _connected() as app:
            people = await app.get_contacts()
            PeerStore().observe(people, contacts=True, complete=True)
            for person in people:
                record = peer_record(person)
                if query and not matches(record, query):
                    continue
                click.echo(json.dumps(record, ensure_ascii=False) if as_json else f"{person.id} {fmt_peer(person)}")
    _run(_contacts())


@main.command(name="find-bot")
@click.argument("query")
def find_bot(query):
    """Find a bot by real name or username across all dialogs."""
    async def _find_bot():
        async with _connected() as app:
            async for dialog in app.get_dialogs():
                chat = dialog.chat
                if (getattr(chat, "is_bot", False) or getattr(chat, "type", None) == enums.ChatType.BOT) and matches(peer_record(chat), query):
                    click.echo(f"{chat.id} {fmt_peer(chat)}")
    _run(_find_bot())


def _last_export_record(path):
    # Read only the tail, including very long captions, rather than loading an archive.
    with path.open("rb") as stream:
        stream.seek(0, os.SEEK_END)
        end = stream.tell()
        if not end:
            return None
        stream.seek(end - 1)
        if stream.read(1) != b"\n":
            raise click.ClickException("Export ends with an incomplete line; preserve it and choose a new output file.")
        position = end - 1
        tail = b""
        while position > 0:
            size = min(4096, position)
            position -= size
            stream.seek(position)
            tail = stream.read(size) + tail
            if b"\n" in tail:
                tail = tail.rsplit(b"\n", 1)[-1]
                break
    try:
        record = json.loads(tail)
        if not isinstance(record.get("id"), int) or not isinstance(record.get("chat_id"), int):
            raise ValueError("missing chat/message ID")
        return record
    except (ValueError, AttributeError) as error:
        raise click.ClickException(f"Cannot resume this export: {error}") from None


@main.command()
@click.argument("chat")
@click.argument("out", type=click.Path(dir_okay=False))
@click.option("--limit", "-n", type=click.IntRange(min=1), default=1000, show_default=True,
              help="Max new messages in this run.")
@click.option("--batch-size", type=click.IntRange(min=1, max=100), default=100, show_default=True,
              help="Release the session after this many messages.")
@click.option("--offset-id", type=click.IntRange(min=0), default=0, help="Start older than this message ID.")
@click.option("--resume", is_flag=True, help="Append older messages after the last complete exported record.")
def export(chat, out, limit, batch_size, offset_id, resume):
    """Export full message context to JSONL in resumable batches."""
    destination = Path(out).expanduser().absolute()
    if destination.is_symlink():
        raise click.ClickException("Output must not be a symlink.")
    previous = None
    if resume:
        if offset_id:
            raise click.ClickException("--resume cannot be combined with --offset-id.")
        if not destination.is_file():
            raise click.ClickException("Resume requires an existing export file.")
        previous = _last_export_record(destination)
        if previous:
            offset_id = previous["id"]
    elif destination.exists():
        raise click.ClickException("Output already exists; use --resume or choose a new file.")

    async def _export():
        written = 0
        cursor = offset_id
        chat_id = None
        # Resolve and validate before opening an output file.
        async with _connected() as app:
            chat_id = await _resolve_chat(app, chat)
        if previous and previous["chat_id"] != chat_id:
            raise click.ClickException("The existing export belongs to a different chat.")
        destination.parent.mkdir(parents=True, exist_ok=True)
        with destination.open("a" if resume else "x", encoding="utf-8") as stream:
            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise click.ClickException("Another export is writing this file; choose a different output or retry later.") from None
            # Recheck the cursor after obtaining the writer lock: another run may
            # have appended records while we were resolving the chat.
            if resume:
                latest = _last_export_record(destination)
                if latest and latest["chat_id"] != chat_id:
                    raise click.ClickException("The existing export belongs to a different chat.")
                cursor = latest["id"] if latest else 0
            while written < limit:
                wanted = min(batch_size, limit - written)
                async with _connected() as app:
                    count = 0
                    async for msg in _iter_history(app, chat_id, limit=wanted, offset_id=cursor):
                        if cursor and msg.id >= cursor:
                            raise click.ClickException("History cursor did not advance; export stopped to avoid duplicates.")
                        _remember([msg])
                        stream.write(json.dumps(message_record(msg, chat_id, app), ensure_ascii=False) + "\n")
                        stream.flush()
                        cursor = msg.id
                        count += 1
                        written += 1
                    os.fsync(stream.fileno())
                if count < wanted:
                    break
                click.echo(f"exported {written}; next offset ID {cursor}", err=True)
                # Give queued commands an opportunity to acquire the session lock.
                await asyncio.sleep(0.25)
        click.echo(f"exported {written} new message(s) to {destination}; next offset ID {cursor}")
    _run(_export())


if __name__ == "__main__":
    main()
