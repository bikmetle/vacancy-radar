"""The commands run by hand: `review` and `groups`. Each returns the text to print."""
import asyncio

from . import db, tg
from .botapi import BotAPI
from .delivery import review_rejected
from .messages import format_candidates, format_groups
from .scanner import AlreadyRunning, lock

TG_NOT_SET_UP = "Telegram groups are not set up: run `python -m hh tg-setup` first."


def review(reset=False, bot=None):
    """Send the next page of not-matching vacancies to Telegram."""
    bot = bot or BotAPI.from_env()
    db.init_db()
    return asyncio.run(review_rejected(bot, bot.admin_id, restart=reset))


def groups_list():
    db.init_db()
    with db.Session() as session:
        groups = db.tg_groups(session)
    if not groups:
        return ("No Telegram groups are searched yet. `python -m hh groups add <title, @username, link or id>` "
                "adds one; `python -m hh groups add` alone lists the groups your account is in.")
    return f"Searched Telegram groups:\n{format_groups(groups)}"


def groups_add(query="", source=None):
    """Add the group that matches `query`; without one, list the account's groups and channels."""
    if source is None:
        if not tg.configured():
            return TG_NOT_SET_UP
        source = tg.TgSource()
    db.init_db()
    query = query.strip()
    try:
        with lock():  # a running scan is using the Telegram session
            if not query:
                listed = asyncio.run(source.dialogs())
                if not listed:
                    return "Your account is in no groups or channels."
                return (f"Your groups and channels (first {len(listed)}):\n{format_candidates(listed)}\n\n"
                        "`python -m hh groups add <id or part of the title>` adds one.")
            added, found = asyncio.run(source.add_group(query))
    except AlreadyRunning:
        return "A scan is running. Try again when it has finished."
    except Exception as e:
        return f"Could not look that up: {e}"
    if added:
        note = " It is a bot chat: its messages are read, but never marked as read." if added.is_bot else ""
        return f"Added: {added.title} ({added.chat_id}). It is read on the next scan.{note}"
    if not found:
        return "No group or channel of your account matches that. `python -m hh groups add` alone shows them."
    return f"{len(found)} match, be more specific (give the id):\n{format_candidates(found[:15])}"


def groups_remove(chat_id):
    """Stop reading a group. The row stays, so a folder sync does not bring it back."""
    db.init_db()
    with db.Session() as session:
        done = db.disable_tg_group(session, chat_id)
        session.commit()
    if not done:
        return "No such group. See `python -m hh groups`."
    return ("Disabled: it is no longer read, even if it is in your Telegram folder. Vacancies already found "
            "there stay. `python -m hh groups add <id>` turns it back on.")
