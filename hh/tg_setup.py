"""Guided setup of the Telegram account that reads vacancy groups:  python -m hh tg-setup

    1. asks for TG_API_ID / TG_API_HASH (from https://my.telegram.org/apps) and saves them to .env
    2. logs the account in with Telethon (phone, code, 2FA password), session saved to auth/
    3. lists the account's groups and channels, so you know what /addgroup can find

Safe to run again: existing values are offered as defaults, and a session that is already logged in is kept.
Secrets are never printed.
"""
import asyncio
import getpass
import os
import re
from pathlib import Path

from . import tg
from .auth import PROJECT_ROOT

ENV_PATH = PROJECT_ROOT / ".env"
API_HASH_RE = re.compile(r"[0-9a-f]{32}")


def set_env_values(path, values):
    """Set KEY=value lines in an env file: replace an existing line, else append. Other lines are kept."""
    path = Path(path)
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    for key, value in values.items():
        new = f"{key}={value}"
        for i, line in enumerate(lines):
            if re.match(rf"\s*{re.escape(key)}\s*=", line):
                lines[i] = new
                break
        else:
            lines.append(new)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def ask(prompt, current="", secret=False, valid=lambda v: bool(v), error="Invalid value, try again."):
    """Prompt until `valid`; empty input keeps `current` when there is one."""
    shown = " [Enter keeps the current value]" if current else ""
    while True:
        read = getpass.getpass if secret else input
        value = read(f"{prompt}{shown}: ").strip() or current
        if valid(value):
            return value
        print(error)


async def check_session():
    """Log in if needed. Returns the account's display name."""
    client = tg.make_client()
    await client.connect()
    try:
        if not await client.is_user_authorized():
            await client.disconnect()
            await client.start()  # asks for phone, code and 2FA password on the terminal
        me = await client.get_me()
        groups = await tg.list_dialogs(client, limit=tg.MAX_LISTED)
    finally:
        await client.disconnect()
    name = " ".join(x for x in (me.first_name, me.last_name) if x) or "account"
    return (f"{name} (@{me.username})" if me.username else name), groups


def require_telethon():
    """Fail before asking for anything when Telethon is missing, naming the Python that is running."""
    try:
        import telethon  # noqa: F401
    except ImportError:
        import sys

        raise SystemExit(
            f"error: Telethon is not installed for this Python ({sys.executable}).\n"
            f"Install it with:  {sys.executable} -m pip install -r requirements.txt"
        ) from None


def main():
    from dotenv import load_dotenv

    require_telethon()

    load_dotenv(ENV_PATH)  # current values become the defaults
    print("Telegram account setup\n")
    print("You need an API id and hash for your Telegram account:")
    print("  1. open https://my.telegram.org/apps and log in with your phone number")
    print("  2. create an application (any name; platform 'Desktop' is fine)")
    print("  3. copy 'App api_id' and 'App api_hash'\n")

    api_id = ask("TG_API_ID (digits)", os.getenv("TG_API_ID", ""), valid=str.isdigit,
                 error="api_id is a number, like 1234567.")
    api_hash = ask("TG_API_HASH (hidden)", os.getenv("TG_API_HASH", ""), secret=True,
                   valid=lambda v: bool(API_HASH_RE.fullmatch(v)),
                   error="api_hash is 32 characters of 0-9 and a-f.")
    set_env_values(ENV_PATH, {"TG_API_ID": api_id, "TG_API_HASH": api_hash})
    os.environ["TG_API_ID"], os.environ["TG_API_HASH"] = api_id, api_hash
    print(f"\nSaved TG_API_ID and TG_API_HASH to {ENV_PATH}\n")

    print("Now logging in. Telegram sends a code to your Telegram app; enter it when asked")
    print("(and your 2FA password, if you have one).\n")
    who, groups = asyncio.run(check_session())
    print(f"\nLogged in as {who}. Session saved to {tg.read_config()[2]}.session\n")

    if groups:
        print(f"Your groups and channels (first {len(groups)}):")
        for g in groups:
            print(f"  {g.chat_id:>16}  {g.title}" + (f"  (@{g.username})" if g.username else ""))
        print("\nNext: run the bot and send it  /addgroup <part of the title or the id>")
    else:
        print("This account is in no groups or channels yet. Join the vacancy groups first, then use /addgroup in the bot.")
    print("\nOn the VPS: copy .env values (TG_API_ID, TG_API_HASH) and auth/telegram.session there; "
          "or run `docker compose run --rm bot python -m hh tg-setup` on the server.")
