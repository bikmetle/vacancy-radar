"""Vacancies from Telegram groups, read with the owner's own account (Telethon).

    groups in `tg_groups`  ->  new messages  ->  store in `tg_vacancies`  ->  (matcher, contacts, bot)

A bot account cannot read groups it is not a member of, so this logs in as a *user*
(`python -m hh tg-login`, once, interactively; the session is saved in `auth/`). Which groups are
searched is kept in the database (`db.TgGroup`) and managed from the bot: /addgroup, /groups, /delgroup.

Reading is incremental: each group remembers the id of the newest message already read. The first
time a group is read only the last `TG_BACKFILL_DAYS` days are taken. Messages that are too short
to be a vacancy, or whose text was already stored (the same post in another group), are skipped.
Everything after that - the LLM check against the CV, company contacts, the cover letter, sending
to the admin - works like for hh.ru vacancies (hh/matcher.py, hh/contacts.py, hh/bot.py).

Settings in .env: TG_API_ID, TG_API_HASH (from https://my.telegram.org/apps), optional TG_SESSION
(session file path, default auth/telegram), TG_BACKFILL_DAYS (default 3).
"""
import asyncio
import hashlib
import logging
import os
import re
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

from . import db
from .auth import PROJECT_ROOT
from .contacts import EMAIL_RE, PHONE_RE, normalize_phone

log = logging.getLogger(__name__)

DEFAULT_SESSION = PROJECT_ROOT / "auth" / "telegram"
DEFAULT_BACKFILL_DAYS = 3
MAX_MESSAGES_PER_GROUP = 1000  # read per group per scan; older unread ones are skipped
MIN_TEXT_LENGTH = 80  # shorter messages are chatter, not vacancies
MAX_LISTED = 40  # chats shown by /addgroup without arguments


class TgConfigError(Exception):
    """Telegram (Telethon) is not set up: missing keys, or the account is not logged in."""


@dataclass
class GroupInfo:
    chat_id: int  # Telethon "marked" id, e.g. -1001234567890 for a supergroup / channel
    title: str
    username: str | None = None


@dataclass
class TgScanResult:
    groups: int = 0
    read: int = 0  # messages looked at
    new: int = 0  # stored as candidate vacancies
    skipped: int = 0  # too short, empty or service messages
    duplicates: int = 0  # text already stored (e.g. the same post in another group)
    failed: list = field(default_factory=list)  # titles of groups that could not be read
    pending_match: int = 0
    seconds: float = 0.0

    def summary(self):
        if not self.groups:
            return "no groups to search yet. Add one with /addgroup."
        text = (
            f"Telegram scan finished in {self.seconds:.0f}s: {self.groups} groups, {self.read} messages read, "
            f"{self.new} new, {self.duplicates} duplicates, {self.skipped} too short or empty. "
            f"{self.pending_match} waiting for CV match."
        )
        if self.failed:
            text += f"\nCould not read: {', '.join(self.failed)}"
        return text


# --- configuration ---------------------------------------------------------------

def configured():
    return bool(os.getenv("TG_API_ID", "").strip() and os.getenv("TG_API_HASH", "").strip())


def read_config():
    """(api_id, api_hash, session path) from the environment."""
    api_id, api_hash = os.getenv("TG_API_ID", "").strip(), os.getenv("TG_API_HASH", "").strip()
    if not api_id.isdigit() or not api_hash:
        raise TgConfigError(
            "TG_API_ID and TG_API_HASH are not set in .env (create an app at https://my.telegram.org/apps)"
        )
    return int(api_id), api_hash, os.getenv("TG_SESSION") or str(DEFAULT_SESSION)


def backfill_days():
    try:
        return max(1, int(os.getenv("TG_BACKFILL_DAYS") or DEFAULT_BACKFILL_DAYS))
    except ValueError:
        return DEFAULT_BACKFILL_DAYS


def make_client():
    """Telethon client for the configured account (not connected yet)."""
    from telethon import TelegramClient

    api_id, api_hash, session = read_config()
    Path(session).parent.mkdir(parents=True, exist_ok=True)
    return TelegramClient(session, api_id, api_hash)


async def login():
    """Interactive one-time login (phone, code, 2FA password are asked on the terminal)."""
    client = make_client()
    await client.start()
    try:
        me = await client.get_me()
        print(f"Logged in as {me.first_name or ''} {('@' + me.username) if me.username else ''}".strip())
    finally:
        await client.disconnect()


# --- reading a message ------------------------------------------------------------

def text_hash(text):
    """Same for the same post however it is spaced or capitalised."""
    return hashlib.sha1(" ".join(text.lower().split()).encode()).hexdigest()


def message_link(chat_id, message_id, username=None):
    """t.me link to a message; None for groups that have no link (basic groups)."""
    if username:
        return f"https://t.me/{username}/{message_id}"
    marked = str(chat_id)
    if marked.startswith("-100"):
        return f"https://t.me/c/{marked[4:]}/{message_id}"
    return None


_HANDLE_RE = re.compile(r"(?<![\w@/.])@([A-Za-z][A-Za-z0-9_]{3,31})\b")
_TME_RE = re.compile(r"(?:https?://)?(?:t|telegram)\.me/([A-Za-z][A-Za-z0-9_]{3,31})\b(?!/\d)")


def post_contacts(text, urls=()):
    """Ways to reach the poster that the message itself gives: @handles, emails, phones, links."""
    handles = []
    for name in _HANDLE_RE.findall(text) + _TME_RE.findall(text):
        if f"@{name}" not in handles and name.lower() != "joinchat" and not name.lower().endswith("bot"):
            handles.append(f"@{name}")
    emails = list(dict.fromkeys(e.lower() for e in EMAIL_RE.findall(text)))
    phones = list(dict.fromkeys(normalize_phone(p) for p in PHONE_RE.findall(text)))
    links = [u for u in dict.fromkeys(urls) if u.startswith(("http://", "https://")) and not _TME_RE.match(u)]
    found = {"handles": handles, "emails": emails, "phones": phones, "links": links[:5]}
    return {k: v for k, v in found.items() if v}


def _entity_urls(message):
    """Addresses hidden behind link text (`[apply](https://...)`)."""
    return [e.url for e in (getattr(message, "entities", None) or []) if getattr(e, "url", None)]


def _sender_name(message):
    """'@username' (or a name) of the person who wrote the message; None for channel posts and bots."""
    sender = getattr(message, "sender", None)
    if sender is None or getattr(sender, "bot", False) or not hasattr(sender, "first_name"):
        return None  # missing, a bot, or a channel / group posting as itself
    if getattr(sender, "username", None):
        return f"@{sender.username}"
    return " ".join(x for x in (sender.first_name, getattr(sender, "last_name", None)) if x) or None


# --- groups -----------------------------------------------------------------------

def _is_group_dialog(dialog):
    return bool(dialog.is_group or dialog.is_channel)


def _info(entity, chat_id):
    return GroupInfo(chat_id, getattr(entity, "title", None) or str(chat_id), getattr(entity, "username", None))


async def list_dialogs(client, limit=MAX_LISTED):
    """The account's groups and channels, as GroupInfo."""
    out = []
    async for dialog in client.iter_dialogs():
        if _is_group_dialog(dialog):
            out.append(_info(dialog.entity, dialog.id))
            if len(out) >= limit:
                break
    return out


async def find_groups(client, query):
    """Groups / channels the account is in that match `query`: a chat id, an @username or t.me link, or part of the title."""
    query = query.strip()
    if re.fullmatch(r"-?\d+", query):
        wanted = {int(query), int(f"-100{query.lstrip('-')}"), -abs(int(query))}
        return [g for g in await list_dialogs(client, limit=10_000) if g.chat_id in wanted]

    explicit = bool(re.match(r"@|(?:https?://)?(?:t|telegram)\.me/", query))  # @name or a link: not a title
    if not explicit:
        needle = query.lower()
        found = [g for g in await list_dialogs(client, limit=10_000) if needle in g.title.lower()]
        if found:
            return found

    name = re.sub(r"^(?:https?://)?(?:t|telegram)\.me/|^@", "", query).strip("/")
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", name):
        return []  # not a username either (a private invite link, or free text without a match)
    from telethon import utils
    from telethon.tl.types import Channel, Chat

    try:
        entity = await client.get_entity(name)
    except (ValueError, TypeError):
        return []
    return [_info(entity, utils.get_peer_id(entity))] if isinstance(entity, (Channel, Chat)) else []


# --- the scan ---------------------------------------------------------------------

async def scan(client, session_factory=None, backfill=None, max_messages=MAX_MESSAGES_PER_GROUP):
    """Store new messages of every enabled group as candidate vacancies; returns a TgScanResult."""
    session_factory = session_factory or db.Session
    backfill = backfill or backfill_days()
    started = time.monotonic()
    result = TgScanResult()

    with session_factory() as session:
        groups = [(g.chat_id, g.title, g.username, g.last_message_id) for g in db.tg_groups(session, enabled_only=True)]
        result.groups = len(groups)

        primed = False
        for chat_id, title, username, last_id in groups:
            try:
                try:
                    entity = await client.get_input_entity(chat_id)
                except ValueError:  # not in the session's cache yet: load the dialog list once
                    if primed:
                        raise
                    primed = True
                    await client.get_dialogs()
                    entity = await client.get_input_entity(chat_id)

                cutoff = None if last_id else db.utcnow() - timedelta(days=backfill)
                newest = last_id or 0
                async for message in client.iter_messages(entity, limit=max_messages, min_id=last_id or 0):
                    newest = max(newest, message.id)
                    if cutoff and db.to_utc_naive(message.date) < cutoff:
                        break
                    result.read += 1
                    text = (getattr(message, "message", None) or "").strip()
                    if len(text) < MIN_TEXT_LENGTH or getattr(message, "action", None):
                        result.skipped += 1
                        continue
                    digest = text_hash(text)
                    if db.tg_text_known(session, digest):
                        result.duplicates += 1
                        continue
                    posted = db.to_utc_naive(message.date)
                    added = db.add_tg_vacancy(
                        session, chat_id, message.id, text, digest, chat_title=title,
                        url=message_link(chat_id, message.id, username), sender=_sender_name(message),
                        posted_at=posted, contacts=post_contacts(text, _entity_urls(message)) or None,
                    )
                    result.new += added is not None

                group = session.get(db.TgGroup, chat_id)
                group.last_message_id, group.last_scanned_at = newest or None, db.utcnow()
                session.commit()
            except asyncio.CancelledError:
                session.rollback()
                raise
            except Exception:
                session.rollback()
                log.exception("could not read Telegram group %s (%s)", title, chat_id)
                result.failed.append(title or str(chat_id))

        result.pending_match = len(db.pending_tg_match(session))

    result.seconds = time.monotonic() - started
    log.info(result.summary())
    return result


class TgSource:
    """The Telethon account as used by the bot: connects when needed, one use at a time.

    A connection is opened per operation and closed afterwards, so the session file is only
    held while something is being read, and /addgroup cannot collide with a running scan.
    """

    def __init__(self, session_factory=None, client_factory=None):
        self.session_factory = session_factory
        self.client_factory = client_factory or make_client
        self._lock = asyncio.Lock()

    @asynccontextmanager
    async def connected(self):
        async with self._lock:
            client = self.client_factory()
            await client.connect()
            try:
                if not await client.is_user_authorized():
                    raise TgConfigError(
                        "the Telegram account is not logged in. Run `python -m hh tg-login` "
                        "(in Docker: `docker compose run --rm bot python -m hh tg-login`) once."
                    )
                yield client
            finally:
                await client.disconnect()

    async def scan(self):
        factory = self.session_factory or db.Session
        with factory() as session:
            if not db.tg_groups(session, enabled_only=True):
                return TgScanResult()  # nothing to read: do not even connect
        async with self.connected() as client:
            return await scan(client, factory)

    async def dialogs(self):
        async with self.connected() as client:
            return await list_dialogs(client)

    async def add_group(self, query):
        """Find a group by id / @username / link / title part. Stores it when exactly one matches.

        Returns (stored GroupInfo or None, all matches).
        """
        async with self.connected() as client:
            found = await find_groups(client, query)
        if len(found) != 1:
            return None, found
        group = found[0]
        with (self.session_factory or db.Session)() as session:
            db.upsert_tg_group(session, group.chat_id, group.title, group.username)
            session.commit()
        return group, found
