"""Redis side of the Telegram bridge: how the login process talks to the admin via the bot.

    login process                       Redis                         bot (hh/bot.py)
    -------------                       -----                         ---------------
    send(text, expects_code) -->  LPUSH <prefix>:tg:outbox  -->  polled every 10 s, sent to admin
                                                                  (a code request is remembered
                                                                   by its Telegram message id)
    ask_code() blocks on     <--  BLPOP <prefix>:login:codes <--  admin *replies* to the request
                                                                  with the code -> RPUSH

Keys (all start with HH_REDIS_PREFIX, default "hh"):
    <prefix>:tg:outbox          list of JSON {"text", "expects_code"}; producers LPUSH, bot RPOPs
    <prefix>:tg:code_msg:<id>   set (with TTL) for every Telegram message that asks for a code
    <prefix>:login:codes        codes sent by the admin, waiting for the login process
    <prefix>:login:waiting      exists while a login process is blocked waiting for a code
    <prefix>:scan:last_run      unix time the last vacancy scan finished (drives the 12 h schedule)
    <prefix>:review:cursor      JSON {"at", "id"}: last non-matching vacancy shown by /review
"""
import json
import logging
import os
import re
import time

import redis

log = logging.getLogger(__name__)

DEFAULT_REDIS_URL = "redis://localhost:6379/0"
DEFAULT_CODE_TIMEOUT = 15 * 60  # seconds to wait for the admin; hh.ru codes live about an hour
CODE_MSG_TTL = 60 * 60

CODE_RE = re.compile(r"^\d{4,8}$")


def get_prefix():
    return os.getenv("HH_REDIS_PREFIX", "hh")


class Keys:
    def __init__(self, prefix=None):
        prefix = prefix or get_prefix()
        self.outbox = f"{prefix}:tg:outbox"
        self.codes = f"{prefix}:login:codes"
        self.waiting = f"{prefix}:login:waiting"
        self.last_scan = f"{prefix}:scan:last_run"
        self.review_cursor = f"{prefix}:review:cursor"
        self._code_msg = f"{prefix}:tg:code_msg:"

    def code_msg(self, message_id):
        return f"{self._code_msg}{message_id}"


def is_configured():
    """True when the environment asks for Telegram-based code entry."""
    return bool(os.getenv("REDIS_URL"))


class CodeTimeout(Exception):
    pass


class TelegramBridge:
    """Blocking client used by the login process."""

    def __init__(self, redis_url=None, timeout=None, prefix=None, client=None):
        # `client` lets tests inject a fake; it must decode responses to str.
        self.redis = client or redis.Redis.from_url(
            redis_url or os.getenv("REDIS_URL") or DEFAULT_REDIS_URL, decode_responses=True
        )
        self.keys = Keys(prefix)
        self.timeout = timeout if timeout is not None else int(
            os.getenv("HH_CODE_TIMEOUT", DEFAULT_CODE_TIMEOUT)
        )

    def send(self, text, expects_code=False):
        """Queue a message for the admin; the bot delivers it within ~10 seconds."""
        payload = json.dumps({"text": text, "expects_code": expects_code}, ensure_ascii=False)
        self.redis.lpush(self.keys.outbox, payload)

    def ask_code(self, text):
        """Ask the admin for a code and block until they reply with one.

        Raises CodeTimeout if nothing arrives within `self.timeout` seconds.
        """
        self.redis.delete(self.keys.codes)  # a code from an earlier request is stale
        self.redis.set(self.keys.waiting, "1", ex=self.timeout + 60)
        try:
            self.send(text, expects_code=True)
            deadline = time.monotonic() + self.timeout
            while True:
                remaining = int(deadline - time.monotonic())
                if remaining <= 0:
                    raise CodeTimeout(f"no code received from the admin within {self.timeout}s")
                item = self.redis.blpop(self.keys.codes, timeout=min(remaining, 30))
                if item:
                    return item[1].strip()
        finally:
            self.redis.delete(self.keys.waiting)

    def code_getter(self, email):
        """A `get_code` callable for `hh.auth.login()` that asks through Telegram."""
        from .auth import LoginError  # local import: auth imports this module lazily too

        def get_code(attempt, max_attempts, error):
            if error is None:
                text = f"hh.ru login: a code was emailed to {email}.\nReply to this message with the code."
            else:
                text = (
                    f"hh.ru login failed (attempt {attempt - 1}/{max_attempts}): {error}\n"
                    f"Reply to this message with a new code (attempt {attempt}/{max_attempts})."
                )
            try:
                return self.ask_code(text)
            except CodeTimeout as e:
                raise LoginError(str(e)) from e

        return get_code
