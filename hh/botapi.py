"""Telegram Bot API: how the scanner talks to the admin (TG_ADMIN_ID).

No bot process runs: a scan sends its messages and, when hh.ru wants an emailed login code, asks
for it in a message and waits for the admin's reply by polling `getUpdates`.
"""
import asyncio
import logging
import os
import re
import time

import requests

from .config import ConfigError

log = logging.getLogger(__name__)

API_URL = "https://api.telegram.org"
TIMEOUT = 30  # seconds per request
LONG_POLL = 50  # seconds Telegram holds a getUpdates request open
MAX_RETRY_AFTER = 60  # the longest "slow down" that is waited out
RETRY_PAUSES = (2, 10)  # seconds before trying again when the connection fails
DEFAULT_CODE_TIMEOUT = 15 * 60  # seconds to wait for the admin; hh.ru codes live about an hour
CODE_RE = re.compile(r"^\d{4,8}$")


class TelegramError(Exception):
    pass


class BotAPI:
    def __init__(self, token, admin_id, session=None, sleep=time.sleep):
        self.token, self.admin_id = token, admin_id
        self.session = session or requests.Session()
        self.sleep = sleep

    @classmethod
    def from_env(cls):
        token = os.getenv("TG_BOT_TOKEN", "").strip()
        admin = os.getenv("TG_ADMIN_ID", "").strip()
        if not token:
            raise ConfigError("TG_BOT_TOKEN is not set in .env")
        if not admin.lstrip("-").isdigit():
            raise ConfigError("TG_ADMIN_ID is not set in .env (your numeric Telegram user id)")
        return cls(token, int(admin))

    def call(self, method, http_timeout=TIMEOUT, **params):
        """The `result` of a Bot API method; TelegramError if it did not work."""
        pauses, slowed = list(RETRY_PAUSES), False
        while True:
            try:
                response = self.session.post(f"{API_URL}/bot{self.token}/{method}", json=params, timeout=http_timeout)
                data = response.json()
            except (requests.RequestException, ValueError) as e:
                if isinstance(e, requests.ConnectionError) and pauses:
                    self.sleep(pauses.pop(0))
                    continue
                # the text of a requests error holds the URL, and with it the token
                raise TelegramError(f"{method} failed: {type(e).__name__}") from None
            if data.get("ok"):
                return data["result"]
            retry_after = (data.get("parameters") or {}).get("retry_after")
            if not slowed and retry_after and retry_after <= MAX_RETRY_AFTER:
                slowed = True
                self.sleep(retry_after)
                continue
            raise TelegramError(f"{method} failed: {data.get('description')}")

    def send(self, text):
        """Send `text` to the admin; returns the message id."""
        return self.call("sendMessage", chat_id=self.admin_id, text=text)["message_id"]

    async def send_message(self, chat_id, text):
        """What hh/delivery.py sends vacancies with."""
        await asyncio.to_thread(self.call, "sendMessage", chat_id=chat_id, text=text)

    def notify(self, text):
        """`send`, for news that must not break what it reports on."""
        try:
            self.send(text)
        except TelegramError:
            log.exception("could not report to the admin")

    def wait_for_code(self, message_id, timeout):
        """The code the admin sends as a reply to message `message_id`, or None after `timeout` seconds."""
        deadline = time.monotonic() + timeout
        offset = None
        while (remaining := int(deadline - time.monotonic())) > 0:
            wait = min(remaining, LONG_POLL)
            params = {"timeout": wait, "allowed_updates": ["message"]}
            if offset:
                params["offset"] = offset
            try:
                updates = self.call("getUpdates", http_timeout=wait + TIMEOUT, **params)
            except TelegramError as e:
                log.warning("%s; asking again", e)
                self.sleep(min(5, remaining))
                continue
            for update in updates:
                offset = update["update_id"] + 1
                message = update.get("message") or {}
                if (message.get("from") or {}).get("id") != self.admin_id:
                    continue
                if (message.get("reply_to_message") or {}).get("message_id") != message_id:
                    continue
                code = (message.get("text") or "").strip()
                if CODE_RE.match(code):
                    return code
                self.notify("A code is 4-8 digits. Reply to the request again with just the code.")
        return None

    def code_getter(self, email, timeout=None):
        """A `get_code` callable for `hh.auth.login()` that asks through Telegram."""
        from .auth import LoginError

        if timeout is None:
            timeout = int(os.getenv("HH_CODE_TIMEOUT") or DEFAULT_CODE_TIMEOUT)

        def get_code(attempt, max_attempts, error):
            if error is None:
                text = f"hh.ru login: a code was emailed to {email}.\nReply to this message with the code."
            else:
                text = (
                    f"hh.ru login failed (attempt {attempt - 1}/{max_attempts}): {error}\n"
                    f"Reply to this message with a new code (attempt {attempt}/{max_attempts})."
                )
            try:
                code = self.wait_for_code(self.send(text), timeout)
            except TelegramError as e:
                raise LoginError(str(e)) from e
            if code is None:
                raise LoginError(f"no code received from the admin within {timeout}s")
            self.notify("Code received, trying to log in...")
            return code

        return get_code
