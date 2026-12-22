"""Vacancies from Telegram groups, read with the owner's own account (Telethon).

    Telegram folder (TG_FOLDER) + groups in `tg_groups`  ->  their UNREAD messages  ->  `tg_vacancies`
        ->  step 1: is it a vacancy?  ->  step 2: does it fit the CV?  ->  contacts, cover letter, bot

A bot account cannot read groups it is not a member of, so this logs in as a *user*
(`python -m hh tg-setup`, once; the session is saved in `auth/`). Which chats are searched:

* every group / channel in the Telegram folder named by `TG_FOLDER` (e.g. "Job"), added to the
  database automatically, and
* any group, channel or *bot chat* added by hand with /addgroup (e.g. a vacancy bot whose digests
  you receive). /delgroup disables one (also a folder one). Chats with people are never read.

Only messages you have not read yet are taken, and each is taken once: a group remembers the id of
the newest message already read. Once a group's messages are safely stored, the group is marked as
read up to its newest message (`TG_MARK_READ=0` turns that off). Only groups and channels are ever
marked - a bot chat is read but never marked, and chats with people are not touched. Telegram keeps one "read up to" point per chat, so
unread messages older than `TG_MAX_AGE_DAYS`, which are ignored, get marked too. Messages too short
to be a vacancy, or whose text was already stored (the same post in another group) are skipped. Some posts only tease and keep the description on a teletype.in or telegra.ph page: that page is opened
and its text is stored with the message, so both LLM steps see the whole vacancy.

The LLM steps live in hh/matcher.py; contacts, the cover letter and sending in hh/contacts.py and hh/bot.py.

Settings in .env: TG_API_ID, TG_API_HASH (from https://my.telegram.org/apps), TG_FOLDER (folder name),
optional TG_SESSION (session file path, default auth/telegram), TG_MAX_AGE_DAYS (default 7),
TG_MARK_READ (default on; 0 = leave messages unread).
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
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from . import contacts as hhcontacts
from . import db
from .auth import PROJECT_ROOT
from .contacts import EMAIL_RE, PHONE_RE, normalize_phone

log = logging.getLogger(__name__)

DEFAULT_SESSION = PROJECT_ROOT / "auth" / "telegram"
DEFAULT_MAX_AGE_DAYS = 7
MAX_MESSAGES_PER_GROUP = 1000  # read per group per scan; older unread ones are skipped
DESCRIPTION_HOSTS = ("teletype.in", "telegra.ph")  # pages that hold a vacancy's description
MAX_LINKED_PAGES = 2  # description pages opened per message
LINKED_PAGE_LIMIT = 8000  # characters kept of one page
MIN_TEXT_LENGTH = 80  # shorter messages are chatter, not vacancies
MAX_LISTED = 40  # chats shown by /addgroup without arguments


class TgConfigError(Exception):
    """Telegram (Telethon) is not set up: missing keys, or the account is not logged in."""


@dataclass
class GroupInfo:
    chat_id: int  # Telethon "marked" id, e.g. -1001234567890 for a supergroup / channel
    title: str
    username: str | None = None
    is_bot: bool = False  # a chat with a bot: read like a group, but never marked as read


@dataclass
class TgScanResult:
    groups: int = 0
    folder_groups: int = 0  # groups in the Telegram folder
    new_groups: int = 0  # of those, added to the database by this scan
    read: int = 0  # unread messages looked at
    marked_read: int = 0  # groups marked as read in Telegram after their messages were stored
    new: int = 0  # stored as candidate vacancies
    skipped: int = 0  # too short, empty or service messages
    duplicates: int = 0  # text already stored (e.g. the same post in another group)
    failed: list = field(default_factory=list)  # titles of groups that could not be read
    pending_check: int = 0  # stored, step 1 (is it a vacancy?) not done yet
    seconds: float = 0.0

    def summary(self):
        if not self.groups:
            return "no groups to search yet. Add one with /addgroup."
        text = (
            f"Telegram scan finished in {self.seconds:.0f}s: {self.groups} groups"
            f"{f' ({self.new_groups} new from the folder)' if self.new_groups else ''}, "
            f"{self.read} unread messages read, {self.new} new, {self.duplicates} duplicates, "
            f"{self.skipped} too short or empty. {self.pending_check} waiting to be sorted."
            f"{f' Marked {self.marked_read} groups as read.' if self.marked_read else ''}"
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


def max_age_days():
    try:
        return max(1, int(os.getenv("TG_MAX_AGE_DAYS") or DEFAULT_MAX_AGE_DAYS))
    except ValueError:
        return DEFAULT_MAX_AGE_DAYS


def mark_read_enabled():
    return os.getenv("TG_MARK_READ", "1").strip().lower() not in ("0", "false", "no", "off")


def folder_name():
    """Name of the Telegram folder whose groups are searched ('' = no folder, only groups added by hand)."""
    return os.getenv("TG_FOLDER", "").strip()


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
    """Addresses hidden behind link text (`[apply](https://...)`) or under the message's link buttons."""
    urls = [e.url for e in (getattr(message, "entities", None) or []) if getattr(e, "url", None)]
    for row in getattr(message, "buttons", None) or []:
        urls += [b.url for b in row if getattr(b, "url", None)]
    return urls


def description_links(text, urls=()):
    """Addresses of description pages (teletype.in, telegra.ph) in a message: in its text, or behind link text."""
    found = re.findall(r"https?://[^\s<>\"')\]]+", text or "") + list(urls)
    out = []
    for url in found:
        url = url.rstrip(".,;:!?")
        host = (urlparse(url).hostname or "").lower()
        if any(host == d or host.endswith("." + d) for d in DESCRIPTION_HOSTS) and urlparse(url).path.strip("/") \
                and url not in out:
            out.append(url)
    return out[:MAX_LINKED_PAGES]


def page_text(html):
    """Readable text of an article page: its <article> (else <main>, else the body), without scripts and menus."""
    soup = BeautifulSoup(html or "", "html.parser")
    for tag in soup(["script", "style", "noscript", "nav", "header", "footer", "form", "svg"]):
        tag.decompose()
    root = soup.find("article") or soup.find("main") or soup.body or soup
    lines = (" ".join(line.split()) for line in root.get_text("\n").splitlines())
    return "\n".join(line for line in lines if line)[:LINKED_PAGE_LIMIT]


def fetch_description(urls):
    """Blocking: the text of the description pages, each under its address; None if none could be read."""
    parts = []
    for url in urls:
        html = hhcontacts.http_get(url) or hhcontacts.http_get(url)  # one retry: a miss would be final
        text = page_text(html) if html else ""
        if text:
            parts.append(f"[{url}]\n{text}")
        else:
            log.warning("could not read the description page %s", url)
    return "\n\n".join(parts) or None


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


def _is_bot_dialog(dialog):
    """A private chat with a bot (a person's chat is not: those are never read)."""
    return bool(getattr(dialog, "is_user", False) and getattr(dialog.entity, "bot", False))


def _info(entity, chat_id):
    return GroupInfo(chat_id, getattr(entity, "title", None) or str(chat_id), getattr(entity, "username", None))


def _dialog_info(dialog):
    if _is_bot_dialog(dialog):
        return GroupInfo(dialog.id, dialog.name or str(dialog.id), None, is_bot=True)  # no t.me links into a private chat
    return _info(dialog.entity, dialog.id)


async def list_dialogs(client, limit=MAX_LISTED, bots=False):
    """The account's groups and channels (and, with `bots`, its chats with bots), as GroupInfo."""
    out = []
    async for dialog in client.iter_dialogs():
        if _is_group_dialog(dialog) or (bots and _is_bot_dialog(dialog)):
            out.append(_dialog_info(dialog))
            if len(out) >= limit:
                break
    return out


async def find_groups(client, query):
    """Groups / channels / bot chats the account has that match `query`: a chat id, an @username or t.me link, or
    part of the title. Chats with people are never found."""
    query = query.strip()
    if re.fullmatch(r"-?\d+", query):
        wanted = {int(query), int(f"-100{query.lstrip('-')}"), -abs(int(query))}
        return [g for g in await list_dialogs(client, limit=10_000, bots=True) if g.chat_id in wanted]

    explicit = bool(re.match(r"@|(?:https?://)?(?:t|telegram)\.me/", query))  # @name or a link: not a title
    if not explicit:
        needle = query.lower()
        found = [g for g in await list_dialogs(client, limit=10_000, bots=True) if needle in g.title.lower()]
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


# --- the Telegram folder ----------------------------------------------------------

def _folder_title(folder):
    title = getattr(folder, "title", None)
    return str(getattr(title, "text", title) or "")  # newer layers wrap the title in TextWithEntities


async def folder_dialogs(client, name, dialogs):
    """The groups / channels among `dialogs` that are in the Telegram folder called `name`.

    Raises TgConfigError, listing the existing folders, when there is no such folder.
    """
    from telethon import utils
    from telethon.tl.functions.messages import GetDialogFiltersRequest

    result = await client(GetDialogFiltersRequest())
    folders = [f for f in getattr(result, "filters", result) if hasattr(f, "include_peers")]
    wanted = name.strip().lower()
    folder = next((f for f in folders if _folder_title(f).strip().lower() == wanted), None)
    if folder is None:
        names = ", ".join(repr(_folder_title(f)) for f in folders) or "none"
        raise TgConfigError(f"Telegram folder {name!r} not found (TG_FOLDER in .env). Your folders: {names}")

    listed = {utils.get_peer_id(p) for p in [*folder.include_peers, *getattr(folder, "pinned_peers", [])]}
    excluded = {utils.get_peer_id(p) for p in getattr(folder, "exclude_peers", [])}
    # A folder may also include "all groups" / "all channels" by type.
    return [
        d for d in dialogs
        if (d.is_group or d.is_channel) and d.id not in excluded and (
            d.id in listed
            or (getattr(folder, "groups", False) and d.is_group)
            or (getattr(folder, "broadcasts", False) and d.is_channel and not d.is_group)
        )
    ]


# --- the scan ---------------------------------------------------------------------

async def scan(client, session_factory=None, folder=None, max_age=None, max_messages=MAX_MESSAGES_PER_GROUP,
               mark_read=None):
    """Store the unread messages of every enabled group as candidate vacancies; returns a TgScanResult.

    Afterwards each group that had unread messages is marked as read in Telegram (`mark_read`, default
    from TG_MARK_READ), but only once its messages are committed, and only if it is a group or channel.

    `folder` is the Telegram folder whose groups are added to the database first (new ones only:
    groups already there, e.g. disabled with /delgroup, are left as they are).
    """
    session_factory = session_factory or db.Session
    cutoff = db.utcnow() - timedelta(days=max_age or max_age_days())
    mark_read = mark_read_enabled() if mark_read is None else mark_read
    started = time.monotonic()
    result = TgScanResult()
    dialogs = {d.id: d async for d in client.iter_dialogs()}

    with session_factory() as session:
        if folder:
            members = await folder_dialogs(client, folder, dialogs.values())
            result.folder_groups = len(members)
            known = {g.chat_id for g in db.tg_groups(session)}
            for d in members:
                if d.id not in known:
                    db.upsert_tg_group(session, d.id, d.name, getattr(d.entity, "username", None))
                    result.new_groups += 1
            session.commit()

        groups = [(g.chat_id, g.title, g.username, g.last_message_id) for g in db.tg_groups(session, enabled_only=True)]
        result.groups = len(groups)

        for chat_id, title, username, last_id in groups:
            try:
                dialog = dialogs.get(chat_id)
                if dialog is None:
                    raise LookupError("the account is not in this chat any more")
                # Unread = newer than what the account has read, and than what an earlier scan took.
                after = max(last_id or 0, getattr(dialog.dialog, "read_inbox_max_id", 0) or 0)
                newest = last_id or 0
                if dialog.unread_count:
                    async for message in client.iter_messages(dialog.input_entity, limit=max_messages, min_id=after):
                        newest = max(newest, message.id)
                        posted = db.to_utc_naive(message.date)
                        if posted < cutoff:
                            break  # newest first: everything after this is older still
                        if getattr(message, "out", False):
                            continue  # the owner's own message
                        result.read += 1
                        await _store_message(session, result, chat_id, title, username, message, posted)

                group = session.get(db.TgGroup, chat_id)
                group.last_message_id, group.last_scanned_at = newest or None, db.utcnow()
                session.commit()
                if mark_read and newest and dialog.unread_count and (dialog.is_group or dialog.is_channel):
                    await _mark_read(client, dialog, newest, result)
            except asyncio.CancelledError:
                session.rollback()
                raise
            except Exception:
                session.rollback()
                log.exception("could not read Telegram group %s (%s)", title, chat_id)
                result.failed.append(title or str(chat_id))

        result.pending_check = len(db.pending_tg_vacancy_check(session))

    result.seconds = time.monotonic() - started
    log.info(result.summary())
    return result


async def _mark_read(client, dialog, up_to, result):
    """Mark the chat as read up to message `up_to`. A failure is logged and does not fail the scan:
    the messages are stored already, and the group's position moves on either way."""
    try:
        await client.send_read_acknowledge(dialog.input_entity, max_id=up_to)
        result.marked_read += 1
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("could not mark %s as read", dialog.name)


async def _store_message(session, result, chat_id, title, username, message, posted):
    text = (getattr(message, "message", None) or "").strip()
    if getattr(message, "action", None):
        result.skipped += 1
        return
    hidden = _entity_urls(message)
    links = description_links(text, hidden)
    if len(text) < MIN_TEXT_LENGTH and not links:
        result.skipped += 1
        return
    digest = text_hash(" ".join([text, *links]))
    if db.tg_text_known(session, digest):
        result.duplicates += 1
        return
    linked = await asyncio.to_thread(fetch_description, links) if links else None
    added = db.add_tg_vacancy(
        session, chat_id, message.id, text, digest, chat_title=title,
        url=message_link(chat_id, message.id, username), sender=_sender_name(message), posted_at=posted,
        contacts=post_contacts(f"{text}\n{linked or ''}", hidden) or None, linked_text=linked,
    )
    result.new += added is not None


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
                        "the Telegram account is not logged in. Run `python -m hh tg-setup` "
                        "(in Docker: `docker compose run --rm bot python -m hh tg-setup`) once."
                    )
                yield client
            finally:
                await client.disconnect()

    async def scan(self):
        factory = self.session_factory or db.Session
        folder = folder_name()
        with factory() as session:
            if not folder and not db.tg_groups(session, enabled_only=True):
                return TgScanResult()  # nothing to read: do not even connect
        async with self.connected() as client:
            return await scan(client, factory, folder=folder)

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
