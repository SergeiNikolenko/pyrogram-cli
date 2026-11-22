"""A local address book: stable Telegram IDs, observed names and explicit aliases."""

import os
import re
import sqlite3
import time
import unicodedata
from contextlib import contextmanager
from pathlib import Path

import click
from pyrogram.errors import UsernameInvalid, UsernameNotOccupied


def normalize(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().replace("ё", "е").split())


def peer_record(peer):
    if peer is None:
        return None
    first = getattr(peer, "first_name", None) or ""
    last = getattr(peer, "last_name", None) or ""
    title = getattr(peer, "title", None) or ""
    username = getattr(peer, "username", None)
    name = f"{first} {last}".strip() or title or (f"@{username}" if username else str(peer.id))
    kind = getattr(peer, "type", None)
    return {"id": peer.id, "name": name, "first_name": first, "last_name": last,
            "title": title, "username": username,
            "type": getattr(kind, "value", None) or ("bot" if getattr(peer, "is_bot", False) else "user")}


def labels(record):
    values = [record["name"], record.get("title", ""), record.get("first_name", ""), record.get("last_name", ""),
              " ".join(filter(None, (record.get("first_name"), record.get("last_name"))))]
    if record.get("username"):
        values += [record["username"], "@" + record["username"]]
    return [value for value in values if value]


def matches(record, query):
    return any(normalize(query) in normalize(value) for value in
               labels(record) + record.get("aliases", []) + record.get("previous_names", []))


class PeerStore:
    def __init__(self, path=None):
        self.path = Path(path or os.getenv("TGCLI_PEERS_DB") or
                         "~/.local/share/tgcli/peers.sqlite3").expanduser().absolute()

    @contextmanager
    def db(self):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Only this address book is opened. The Telegram session is never copied.
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        self.path.chmod(0o600)
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS peers (
                    id INTEGER PRIMARY KEY, record TEXT NOT NULL, seen REAL NOT NULL,
                    in_dialogs INTEGER NOT NULL DEFAULT 0, in_contacts INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS names (
                    peer_id INTEGER NOT NULL, name TEXT NOT NULL, normalized TEXT NOT NULL,
                    kind TEXT NOT NULL, PRIMARY KEY(peer_id, normalized, kind));
                CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            """)
            with db:
                yield db
        finally:
            db.close()

    def observe(self, peers, *, dialogs=False, contacts=False, complete=False):
        import json

        records = {peer.id: peer_record(peer) for peer in peers if peer is not None}
        now = time.time()
        with self.db() as db:
            if complete:
                if dialogs:
                    db.execute("UPDATE peers SET in_dialogs=0")
                if contacts:
                    db.execute("UPDATE peers SET in_contacts=0")
            known = {row["id"]: json.loads(row["record"]) for row in db.execute("SELECT id,record FROM peers")}
            for record in records.values():
                if record["username"]:
                    for old_id, old in known.items():
                        if old_id != record["id"] and old.get("username") and normalize(old["username"]) == normalize(record["username"]):
                            old["username"] = None
                            db.execute("UPDATE peers SET record=? WHERE id=?",
                                       (json.dumps(old, ensure_ascii=False), old_id))
                db.execute("""INSERT INTO peers(id, record, seen, in_dialogs, in_contacts)
                    VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET record=excluded.record,
                    seen=excluded.seen, in_dialogs=MAX(peers.in_dialogs, excluded.in_dialogs),
                    in_contacts=MAX(peers.in_contacts, excluded.in_contacts)""",
                           (record["id"], json.dumps(record, ensure_ascii=False), now, int(dialogs), int(contacts)))
                # Keep previous display names, never previous usernames (which can be reassigned).
                name = record["name"]
                if not name.startswith("@") and name != str(record["id"]):
                    db.execute("INSERT OR IGNORE INTO names VALUES(?,?,?, 'observed')",
                               (record["id"], name, normalize(name)))
            if complete:
                for key, enabled in (("dialogs_sync", dialogs), ("contacts_sync", contacts)):
                    if enabled:
                        db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key, str(now)))
        return len(records)

    def records(self):
        import json

        with self.db() as db:
            records = {row["id"]: {**json.loads(row["record"]), "last_seen": row["seen"],
                                   "in_dialogs": bool(row["in_dialogs"]),
                                   "in_contacts": bool(row["in_contacts"]),
                                   "aliases": [], "previous_names": []}
                       for row in db.execute("SELECT * FROM peers ORDER BY id")}
            for row in db.execute("SELECT * FROM names ORDER BY name"):
                if row["peer_id"] in records:
                    field = "aliases" if row["kind"] == "manual" else "previous_names"
                    records[row["peer_id"]][field].append(row["name"])
            return list(records.values())

    def fresh(self):
        with self.db() as db:
            timestamps = dict(db.execute("SELECT key,value FROM meta"))
        return all(time.time() - float(timestamps.get(key, 0)) < 86400
                   for key in ("dialogs_sync", "contacts_sync"))

    def lookup(self, target):
        needle = normalize(target)
        return [record for record in self.records()
                if any(normalize(value) == needle for value in
                       labels(record) + record["aliases"] + record["previous_names"])]

    def alias(self, peer_id, name, *, remove=False):
        normalized = normalize(name)
        if not normalized or normalized in ("me", "self") or normalized.lstrip("-").isdigit() or name.startswith("@"):
            raise click.ClickException("Alias must be a nonempty name, not an ID, @username, me or self.")
        with self.db() as db:
            if not db.execute("SELECT 1 FROM peers WHERE id=?", (peer_id,)).fetchone():
                raise click.ClickException("Unknown peer ID; run `tgcli peers sync` first.")
            if remove:
                db.execute("DELETE FROM names WHERE peer_id=? AND normalized=? AND kind='manual'",
                           (peer_id, normalized))
            else:
                db.execute("INSERT OR REPLACE INTO names VALUES(?,?,?,'manual')", (peer_id, name, normalized))


async def sync_peers(app, store):
    peers = [dialog.chat async for dialog in app.get_dialogs()]
    contacts = await app.get_contacts()
    # Mark a snapshot complete only after both network requests succeed.
    store.observe(peers, dialogs=True, complete=True)
    store.observe(contacts, contacts=True, complete=True)
    return {"dialogs": len(peers), "contacts": len(contacts), "database": str(store.path)}


def unique(records, target):
    if len(records) > 1:
        candidates = "; ".join(f"{r['id']}: {r['name']}" +
                               (f" (@{r['username']})" if r.get("username") else "") for r in records)
        raise click.ClickException(f"Ambiguous chat {target!r}. Use an ID: {candidates}")
    return records[0]["id"] if records else None


async def resolve_chat(app, target, store=None):
    store = store or PeerStore()
    target = target.strip()
    if target.casefold() in ("me", "self"):
        return (await app.get_me()).id
    if target.lstrip("-").isdigit():
        return int(target)
    if target.startswith("@"):
        peer = await app.get_chat(target)
        store.observe([peer])
        return peer.id
    # A complete fresh snapshot avoids repeated network scans and catches collisions.
    if not store.fresh():
        await sync_peers(app, store)
    result = unique(store.lookup(target), target)
    if result is not None:
        record = next(record for record in store.lookup(target) if record["id"] == result)
        if record.get("username") and normalize(record["username"]) == normalize(target):
            # Usernames can change owners; validate even a cached bare username.
            peer = await app.get_chat("@" + target)
            store.observe([peer])
            return peer.id
        return result
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{4,31}", target):
        try:
            peer = await app.get_chat("@" + target)
        except (UsernameInvalid, UsernameNotOccupied):
            pass
        else:
            store.observe([peer])
            return peer.id
    raise click.ClickException(f"Chat not found: {target!r}. Refresh with `tgcli peers sync` or use an ID/@username.")
