"""Telegram bot (aiogram 3): the admin's remote control for the hh.ru login.

* Every POLL_INTERVAL seconds a scheduled task drains the Redis outbox and sends each queued
  message to the admin. Messages that ask for a login code are remembered by Telegram message id.
* When the admin *replies* to such a message with a code, the code is pushed to Redis, where
  the blocked login process picks it up (see hh/bridge.py for the key layout).
* `/check` starts a scan of hh.ru (hh/scan.py) and Habr Career (hh/habr.py); a second scheduled task starts one daily at each
  of SCAN_TIMES (06:00 and 10:00 UTC; HH_SCAN_TIMES overrides). The scan runs in a worker thread, so the bot keeps answering - which
  is what lets the admin send a login code while the scan waits for it.
* The same scan then searches founditgulf.com (hh/foundit.py, no login); its jobs are stored with
  the hh.ru ones and go through the same steps below. `FG_SCAN=0` turns it off.
* bayt.com (hh/bayt.py) is searched the same way, only with `BAYT_SCAN=1`.
* After every scan the new vacancies are checked against the CV by an LLM (hh/matcher.py) and
  the ones that match are sent to the admin, then marked as sent in the database. Each message
  also lists the company's contacts found on the internet (hh/contacts.py) and carries a short
  cover letter in Russian and English written by the LLM (hh/matcher.py).

* After the job sites, the same pipeline runs over the unread messages of the Telegram
  groups (hh/tg.py, read with the owner's own account through Telethon; the groups are those in the
  Telegram folder TG_FOLDER plus any added by hand). Each new message goes through two LLM steps -
  is it a vacancy at all? then does that vacancy fit the CV? - and the matching ones are sent with
  the poster's contacts, the company's contacts from the internet and a cover letter.
  Groups are managed with `/groups`, `/addgroup`, `/delgroup`.

* `/review` pages through the vacancies the LLM judged *not* matching the CV, newest first, so
  the admin can double-check the verdicts. The position is kept in Redis; `/review reset` starts
  over from the newest.

Only messages from TG_ADMIN_ID are handled; everyone else is ignored.

This module wires things together: the outbox relay, the command handlers and startup. The scan
schedule is in hh/scanner.py, sending vacancies in hh/delivery.py, message texts in hh/messages.py.

Run:  python -m hh bot        (needs TG_BOT_TOKEN, TG_ADMIN_ID, REDIS_URL in .env)
"""
import asyncio
import json
import logging
import os
import re

import redis.asyncio as aioredis
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import Message

from . import db
from . import bayt as hhbayt
from . import foundit as hhfoundit
from . import habr as hhhabr
from . import matcher as hhmatcher
from . import tg as hhtg
from .bridge import CODE_MSG_TTL, CODE_RE, DEFAULT_REDIS_URL, Keys
from .config import ConfigError, env_flag, load_env
from .delivery import review_rejected, send_matches, send_tg_matches
from .messages import format_candidates, format_groups
from .scanner import Scanner, scan_times, scheduled_scans

log = logging.getLogger(__name__)

POLL_INTERVAL = 10  # seconds


TG_NOT_SET_UP = "Telegram groups are not set up: put TG_API_ID and TG_API_HASH in .env, then run `python -m hh tg-login`."


async def drain_outbox(bot, r, keys, admin_id):
    """Send every queued message to the admin. Returns how many were sent."""
    sent_count = 0
    while raw := await r.rpop(keys.outbox):
        item = json.loads(raw)
        try:
            sent = await bot.send_message(admin_id, item["text"])
        except Exception:
            log.exception("could not send a message to the admin; will retry")
            await r.rpush(keys.outbox, raw)  # back to the front of the queue (we RPOP from the right)
            break
        if item.get("expects_code"):
            await r.set(keys.code_msg(sent.message_id), "1", ex=CODE_MSG_TTL)
        sent_count += 1
    return sent_count


async def poll_outbox(bot, r, keys, admin_id, interval=POLL_INTERVAL):
    """The scheduled task: check Redis every `interval` seconds, forever."""
    while True:
        try:
            await drain_outbox(bot, r, keys, admin_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("outbox poll failed")
        await asyncio.sleep(interval)


def _habr_scan_job():
    """Blocking: store new Habr Career vacancies."""
    return hhhabr.run_job().summary()


def _match_job():
    """Blocking: judge new vacancies; '' when there was nothing to do (no message needed)."""
    result = hhmatcher.run_job()
    return result.summary() if result.evaluated or result.failed else ""


def _tg_match_job():
    """Blocking: sort new Telegram messages (vacancy or not), then match the vacancies; '' when there was nothing to do."""
    return hhmatcher.run_tg_job().summary()


def _fg_job():
    """Blocking: search founditgulf.com; returns a summary."""
    return hhfoundit.run_job().summary()


def _bayt_job():
    """Blocking: search bayt.com; returns a summary."""
    return hhbayt.run_job().summary()


async def _tg_scan(tg):
    """Read the Telegram groups; '' (no message) when there are none to read."""
    result = await tg.scan()
    return result.summary() if result.groups else ""


def build_router(r, keys, admin_id, scanner=None, tg=None, session_factory=None):
    """`tg` is a `hh.tg.TgSource`; without it the group commands say Telegram is not set up."""
    factory = session_factory or db.Session

    router = Router()
    router.message.filter(F.from_user.id == admin_id)

    @router.message(Command("check"))
    async def on_check(message: Message):
        if scanner is None:
            await message.reply("Scanning is not configured.")
        elif scanner.spawn("Scan"):
            await message.reply(
                "Scan started. I'll report when it is done, then check the new vacancies against "
                "your CV and send the ones that match (and ask for a login code if needed)."
            )
        else:
            await message.reply("A scan is already running.")

    @router.message(Command("review"))
    async def on_review(message: Message, command: CommandObject):
        restart = (command.args or "").strip().lower() == "reset"
        status = await review_rejected(message.bot, r, keys, admin_id, restart=restart)
        await message.reply(status)

    @router.message(Command("groups"))
    async def on_groups(message: Message):
        def load():
            with factory() as session:
                return db.tg_groups(session)

        groups = await asyncio.to_thread(load)
        if not groups:
            await message.reply("No Telegram groups are searched yet. /addgroup <title, @username, link or id> adds one; "
                                "/addgroup alone lists the groups your account is in.")
        else:
            await message.reply(f"Searched Telegram groups:\n{format_groups(groups)}")

    @router.message(Command("addgroup"))
    async def on_addgroup(message: Message, command: CommandObject):
        if tg is None:
            await message.reply(TG_NOT_SET_UP)
            return
        query = (command.args or "").strip()
        try:
            if not query:
                listed = await tg.dialogs()
                await message.reply(
                    "Your groups and channels (first %d):\n%s\n\n/addgroup <id or part of the title> adds one."
                    % (len(listed), format_candidates(listed)) if listed else "Your account is in no groups or channels.")
                return
            added, found = await tg.add_group(query)
        except Exception as e:
            log.exception("/addgroup failed")
            await message.reply(f"Could not look that up: {e}")
            return
        if added:
            note = " It is a bot chat: its messages are read, but never marked as read." if added.is_bot else ""
            await message.reply(f"Added: {added.title} ({added.chat_id}). It is read on the next /check.{note}")
        elif not found:
            await message.reply("No group or channel of your account matches that. Try /addgroup alone to see them.")
        else:
            await message.reply(f"{len(found)} match, be more specific (send the id):\n{format_candidates(found[:15])}")

    @router.message(Command("delgroup"))
    async def on_delgroup(message: Message, command: CommandObject):
        arg = (command.args or "").strip()
        if not re.fullmatch(r"-?\d+", arg):
            await message.reply("Usage: /delgroup <id> (ids are in /groups).")
            return

        def disable():
            with factory() as session:
                done = db.disable_tg_group(session, int(arg))
                session.commit()
                return done

        if await asyncio.to_thread(disable):
            await message.reply("Disabled: it is no longer read, even if it is in your Telegram folder. "
                                "Vacancies already found there stay. /addgroup <id> turns it back on.")
        else:
            await message.reply("No such group. See /groups.")

    @router.message(F.reply_to_message, F.text)
    async def on_reply(message: Message):
        if not await r.exists(keys.code_msg(message.reply_to_message.message_id)):
            await message.reply("That message is not a code request. Reply to the latest one.")
            return
        code = message.text.strip()
        if not CODE_RE.match(code):
            await message.reply("A code is 4-8 digits. Reply to the request again with just the code.")
            return
        if not await r.exists(keys.waiting):
            await message.reply("No login is waiting for a code right now.")
            return
        await r.rpush(keys.codes, code)
        await message.reply("Code received, trying to log in...")

    @router.message()
    async def on_other(message: Message):
        await message.reply("Send /check to scan hh.ru, Habr Career, founditgulf and your Telegram groups, /review to look through the vacancies that did not match your CV, or /groups to manage the Telegram groups. To enter a login code, reply to the message that asks for it.")

    return router


def read_config():
    token = os.getenv("TG_BOT_TOKEN", "").strip()
    admin = os.getenv("TG_ADMIN_ID", "").strip()
    if not token:
        raise ConfigError("TG_BOT_TOKEN is not set in .env")
    if not admin.lstrip("-").isdigit():
        raise ConfigError("TG_ADMIN_ID is not set in .env (your numeric Telegram user id)")
    return token, int(admin), os.getenv("REDIS_URL") or DEFAULT_REDIS_URL


async def run():
    token, admin_id, redis_url = read_config()
    r = aioredis.from_url(redis_url, decode_responses=True)
    keys = Keys()
    bot = Bot(token)
    db.init_db()
    tg = hhtg.TgSource() if hhtg.configured() else None  # the Telegram groups part is optional
    tg_steps = {} if tg is None else dict(
        tg_scan_fn=lambda: _tg_scan(tg),
        tg_match_fn=_tg_match_job,
        tg_send_fn=lambda: send_tg_matches(bot, admin_id, letter_fn=hhmatcher.cover_letter_for_post),
    )
    scanner = Scanner(
        bot, r, keys, admin_id, times=scan_times(),
        habr_scan_fn=_habr_scan_job if env_flag("HABR_SCAN") else None,
        fg_scan_fn=_fg_job if env_flag("FG_SCAN") else None,
        bayt_scan_fn=_bayt_job if os.getenv("BAYT_SCAN", "").strip() == "1" else None,
        match_fn=_match_job,
        send_fn=lambda: send_matches(bot, admin_id, letter_fn=hhmatcher.cover_letter_for),
        **tg_steps,
    )
    dp = Dispatcher()
    dp.include_router(build_router(r, keys, admin_id, scanner, tg))

    background = []

    @dp.startup()
    async def start_tasks():
        background.append(asyncio.create_task(poll_outbox(bot, r, keys, admin_id)))
        background.append(asyncio.create_task(scheduled_scans(scanner)))
        log.info(
            "bot started; polling Redis every %ss, scanning daily at %s UTC",
            POLL_INTERVAL, ", ".join(f"{t:%H:%M}" for t in scanner.times),
        )

    @dp.shutdown()
    async def stop_tasks():
        for task in background:
            task.cancel()

    try:
        await dp.start_polling(bot)
    finally:
        await r.aclose()
        await bot.session.close()


def main():
    load_env()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    asyncio.run(run())
