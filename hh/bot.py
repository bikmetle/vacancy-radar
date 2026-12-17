"""Telegram bot (aiogram 3): the admin's remote control for the hh.ru login.

* Every POLL_INTERVAL seconds a scheduled task drains the Redis outbox and sends each queued
  message to the admin. Messages that ask for a login code are remembered by Telegram message id.
* When the admin *replies* to such a message with a code, the code is pushed to Redis, where
  the blocked login process picks it up (see hh/bridge.py for the key layout).

Only messages from TG_ADMIN_ID are handled; everyone else is ignored.

Run:  python -m hh bot        (needs TG_BOT_TOKEN, TG_ADMIN_ID, REDIS_URL in .env)
"""
import asyncio
import json
import logging
import os

import redis.asyncio as aioredis
from aiogram import Bot, Dispatcher, F, Router
from aiogram.types import Message

from .bridge import CODE_MSG_TTL, CODE_RE, DEFAULT_REDIS_URL, Keys

log = logging.getLogger(__name__)

POLL_INTERVAL = 10  # seconds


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


def build_router(r, keys, admin_id):
    router = Router()
    router.message.filter(F.from_user.id == admin_id)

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
        await message.reply("To enter a login code, reply to the message that asks for it.")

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
    dp = Dispatcher()
    dp.include_router(build_router(r, keys, admin_id))

    poller = None

    @dp.startup()
    async def start_poller():
        nonlocal poller
        poller = asyncio.create_task(poll_outbox(bot, r, keys, admin_id))
        log.info("bot started; polling Redis every %ss", POLL_INTERVAL)

    @dp.shutdown()
    async def stop_poller():
        if poller:
            poller.cancel()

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
