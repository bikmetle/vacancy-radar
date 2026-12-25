"""CLI:
    python -m hh login [--out DIR] [--terminal]   log in; the code is asked through Telegram
                                                  when REDIS_URL is set, else on the terminal
    python -m hh bot                              run the Telegram bot
    python -m hh tg-setup                         guided setup of the Telegram account (api keys + login)
    python -m hh tg-login                         log the Telegram account in (Telethon), to read groups
"""
import argparse
import asyncio
import sys

from .auth import DEFAULT_AUTH_DIR, LoginError, login_from_env
from .config import ConfigError, load_env


# The other modules are imported inside the commands, so e.g. `login` works without aiogram installed.

def _bot(args):
    from . import bot

    try:
        bot.main()
    except ConfigError as e:
        sys.exit(f"error: {e}")
    except KeyboardInterrupt:
        pass


def _tg_setup(args):
    from . import tg_setup

    try:
        tg_setup.main()
    except (KeyboardInterrupt, EOFError):
        print("\nCancelled.")
    except Exception as e:
        sys.exit(f"error: {e}")


def _tg_login(args):
    from . import tg

    load_env()
    try:
        asyncio.run(tg.login())
    except tg.TgConfigError as e:
        sys.exit(f"error: {e}")
    except KeyboardInterrupt:
        pass


def _login(args):
    try:
        login_from_env(auth_dir=args.out, terminal=args.terminal)
    except LoginError as e:
        sys.exit(f"error: {e}")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m hh")
    sub = ap.add_subparsers(dest="command", required=True)

    def command(name, run, help):
        parser = sub.add_parser(name, help=help)
        parser.set_defaults(run=run)
        return parser

    p = command("login", _login, "log in with an emailed code and save cookies/headers")
    p.add_argument("--out", default=DEFAULT_AUTH_DIR, help="output dir (default: ./auth)")
    p.add_argument("--terminal", action="store_true", help="ask for the code on the terminal, not via Telegram")
    command("bot", _bot, "run the Telegram bot (relays login codes from the admin)")
    command("tg-setup", _tg_setup, "guided setup: save TG_API_ID / TG_API_HASH to .env, log in, list your groups")
    command("tg-login", _tg_login, "log in the Telegram account that reads the vacancy groups (asks on the terminal)")

    args = ap.parse_args(argv)
    args.run(args)


if __name__ == "__main__":
    main()
