"""Telegram bot (aiogram 3): the admin's remote control for the hh.ru login.

* Every POLL_INTERVAL seconds a scheduled task drains the Redis outbox and sends each queued
  message to the admin. Messages that ask for a login code are remembered by Telegram message id.
* When the admin *replies* to such a message with a code, the code is pushed to Redis, where
  the blocked login process picks it up (see hh/bridge.py for the key layout).
* `/check` starts a scan of hh.ru (hh/scan.py); a second scheduled task starts one every
  SCAN_INTERVAL (12 h). The scan runs in a worker thread, so the bot keeps answering - which
  is what lets the admin send a login code while the scan waits for it.

Only messages from TG_ADMIN_ID are handled; everyone else is ignored.

Run:  python -m hh bot        (needs TG_BOT_TOKEN, TG_ADMIN_ID, REDIS_URL in .env)
"""
import asyncio
import json
import logging
import os
import time

import redis.asyncio as aioredis
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command
from aiogram.types import Message

from . import scan as hhscan
from .bridge import CODE_MSG_TTL, CODE_RE, DEFAULT_REDIS_URL, Keys

log = logging.getLogger(__name__)

POLL_INTERVAL = 10  # seconds
SCAN_INTERVAL = 12 * 60 * 60  # seconds between scheduled scans
SCAN_MAX_SLEEP = 10 * 60  # re-check the schedule at least this often (a manual /check moves it)


class ConfigError(Exception):
    pass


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


def scan_interval():
    return float(os.getenv("HH_SCAN_INTERVAL_HOURS", "12")) * 3600


class Scanner:
    """Runs hh.ru scans one at a time and reports the outcome to the admin."""

    def __init__(self, bot, r, keys, admin_id, scan_fn=None, interval=SCAN_INTERVAL):
        self.bot, self.r, self.keys, self.admin_id = bot, r, keys, admin_id
        self.scan_fn = scan_fn or (lambda: hhscan.run_job().summary())  # blocking; run in a thread
        self.interval = interval
        self._busy = False
        self._tasks = set()  # strong references, so running scans are not garbage collected

    @property
    def running(self):
        return self._busy

    def spawn(self, label):
        """Start a scan in the background. Returns False if one is already running."""
        if self._busy:
            return False
        self._busy = True  # set before any await, so a second /check cannot slip in
        task = asyncio.create_task(self._run(label))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return True

    async def run(self, label="Scan"):
        """Run one scan, wait for it, and report. Does nothing if one is already running."""
        if self._busy:
            return
        self._busy = True
        await self._run(label)

    async def _run(self, label):
        try:
            text = f"{label}: " + await asyncio.to_thread(self.scan_fn)
        except Exception as e:
            log.exception("scan failed")
            text = f"{label} failed: {e}"
        finally:
            # Also after a failure: a broken scan must not be retried every few minutes.
            # Recorded before `_busy` is cleared so the scheduler cannot see a stale time.
            try:
                await self.r.set(self.keys.last_scan, str(time.time()))
            except Exception:
                log.exception("could not record the scan time")
            self._busy = False
        try:
            await self.bot.send_message(self.admin_id, text)
        except Exception:
            log.exception("could not report the scan result to the admin")

    async def seconds_until_due(self):
        last = await self.r.get(self.keys.last_scan)
        if last is None:
            return 0.0  # never ran: scan right away
        return max(0.0, float(last) + self.interval - time.time())


async def scheduled_scans(scanner, max_sleep=SCAN_MAX_SLEEP, error_delay=60):
    """The second scheduled task: start a scan whenever `scanner.interval` has passed."""
    while True:
        try:
            if scanner.running:
                await asyncio.sleep(1)
                continue
            due = await scanner.seconds_until_due()
            if due <= 0:
                await scanner.run("Scheduled scan")
            else:
                await asyncio.sleep(min(due, max_sleep))
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("scan scheduler failed")
            await asyncio.sleep(error_delay)


def build_router(r, keys, admin_id, scanner=None):
    router = Router()
    router.message.filter(F.from_user.id == admin_id)

    @router.message(Command("check"))
    async def on_check(message: Message):
        if scanner is None:
            await message.reply("Scanning is not configured.")
        elif scanner.spawn("Scan"):
            await message.reply("Scan started. I'll report when it is done (and ask for a login code if needed).")
        else:
            await message.reply("A scan is already running.")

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
        await message.reply("Send /check to scan hh.ru. To enter a login code, reply to the message that asks for it.")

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
    scanner = Scanner(bot, r, keys, admin_id, interval=scan_interval())
    dp = Dispatcher()
    dp.include_router(build_router(r, keys, admin_id, scanner))

    background = []

    @dp.startup()
    async def start_tasks():
        background.append(asyncio.create_task(poll_outbox(bot, r, keys, admin_id)))
        background.append(asyncio.create_task(scheduled_scans(scanner)))
        log.info(
            "bot started; polling Redis every %ss, scanning hh.ru every %.0fh",
            POLL_INTERVAL, scanner.interval / 3600,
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
    from dotenv import load_dotenv

    from .auth import PROJECT_ROOT

    load_dotenv(PROJECT_ROOT / ".env")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    asyncio.run(run())
