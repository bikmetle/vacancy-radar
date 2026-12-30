"""Getting vacancies to the admin: new matches (job sites and Telegram) and the `review` pages.

A vacancy is marked as sent (or the review cursor moved) only once Telegram accepted the message.
"""
import asyncio
import json
import logging
from datetime import datetime

from . import contacts as hhcontacts
from . import db
from .messages import format_match, format_rejected, format_tg_match

log = logging.getLogger(__name__)

MATCH_SEND_LIMIT = 50  # matches sent per run; the rest stay unsent and go out next time
MATCH_SEND_PAUSE = 1.0  # seconds between messages (Telegram throttles a chat to about 1/s)
REVIEW_PAGE_SIZE = 5  # rejected vacancies shown per `review`
REVIEW_CURSOR = "review_cursor"  # its key in the `state` table
REVIEW_PAUSE = 0.5  # seconds between those messages


def read_review_cursor(session):
    """Where `review` stopped: `(datetime, id)`, or None to start from the newest."""
    raw = db.get_state(session, REVIEW_CURSOR)
    if not raw:
        return None
    try:
        data = json.loads(raw)
        return datetime.fromisoformat(data["at"]), int(data["id"])
    except (ValueError, KeyError, TypeError):
        log.warning("ignoring a broken review cursor: %r", raw)
        return None


async def review_rejected(bot, admin_id, session_factory=None, size=REVIEW_PAGE_SIZE,
                          pause=REVIEW_PAUSE, restart=False):
    """Send the next page of not-matching vacancies, newest to oldest, and move the cursor.

    The cursor advances only past messages Telegram accepted. Returns a status line for the admin.
    """
    factory = session_factory or db.Session

    def load():
        with factory() as session:
            if restart:
                db.set_state(session, REVIEW_CURSOR, None)
                session.commit()
            after = read_review_cursor(session)
            return after, db.rejected_page(session, after, size)

    def move(vacancy):
        at, vid = db.review_position(vacancy)
        with factory() as session:
            db.set_state(session, REVIEW_CURSOR, json.dumps({"at": at.isoformat(), "id": vid}))
            session.commit()

    after, (page, remaining) = await asyncio.to_thread(load)
    if not page:
        if after is None:
            return "No rejected vacancies yet."
        return "That was the last one. `python -m hh review --reset` starts again from the newest."
    for i, vacancy in enumerate(page):
        try:
            await bot.send_message(admin_id, format_rejected(vacancy))
        except Exception:
            log.exception("could not send vacancy %s for review", vacancy.id)
            return "Could not send a vacancy; `python -m hh review` continues from there."
        await asyncio.to_thread(move, vacancy)
        if pause and i < len(page) - 1:
            await asyncio.sleep(pause)
    return f"{remaining} older not matching left. `python -m hh review` for more." if remaining else \
        "That was the last one. `python -m hh review --reset` starts again from the newest."


async def _send_unsent(bot, admin_id, factory, limit, pause, letter_fn, *,
                       unsent, find_contacts, format_message, mark_sent, label):
    """Send what `unsent` returns, one message each, marking each as sent once Telegram took it.

    The contact search and the cover letter are best effort and blocking (run in a thread).
    After a failed send it stops: the rest stays unsent and is picked up by the next run.
    Returns how many were sent.
    """
    def load():
        with factory() as session:
            return unsent(session, limit)

    def compose(vacancy):
        try:
            contacts = find_contacts(factory, vacancy.id)
        except Exception:
            log.exception("contact search failed for %s %s; sending without contacts", label, vacancy.id)
            contacts = None
        letter = None
        if letter_fn is not None:
            try:
                letter = letter_fn(vacancy)
            except Exception:
                log.exception("cover letter failed for %s %s; sending without it", label, vacancy.id)
        return format_message(vacancy, contacts, letter)

    def mark(vacancy_id):
        with factory() as session:
            mark_sent(session, vacancy_id)
            session.commit()

    sent = 0
    for vacancy in await asyncio.to_thread(load):
        text = await asyncio.to_thread(compose, vacancy)
        try:
            await bot.send_message(admin_id, text)
        except Exception:
            log.exception("could not send %s %s to the admin; will retry next run", label, vacancy.id)
            break
        await asyncio.to_thread(mark, vacancy.id)
        sent += 1
        if pause:
            await asyncio.sleep(pause)
    return sent


async def send_matches(bot, admin_id, session_factory=None, limit=MATCH_SEND_LIMIT, pause=MATCH_SEND_PAUSE,
                       letter_fn=None):
    """Send matching hh.ru vacancies the admin has not seen yet; returns how many were sent.

    `letter_fn(vacancy)` (blocking) returns a (russian, english) cover letter for the message;
    without it, or when it fails, the vacancy is sent without a letter.
    """
    return await _send_unsent(
        bot, admin_id, session_factory or db.Session, limit, pause, letter_fn,
        unsent=db.unsent_matches, find_contacts=hhcontacts.contacts_for_vacancy,
        format_message=format_match, mark_sent=db.mark_sent, label="vacancy",
    )


async def send_tg_matches(bot, admin_id, session_factory=None, limit=MATCH_SEND_LIMIT, pause=MATCH_SEND_PAUSE,
                          letter_fn=None):
    """`send_matches` for vacancies found in Telegram groups."""
    return await _send_unsent(
        bot, admin_id, session_factory or db.Session, limit, pause, letter_fn,
        unsent=db.unsent_tg_matches, find_contacts=hhcontacts.contacts_for_tg_vacancy,
        format_message=format_tg_match, mark_sent=db.mark_tg_sent, label="Telegram vacancy",
    )
