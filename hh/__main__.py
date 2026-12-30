"""CLI:
    python -m hh scan                             scan every source and send the matches (cron runs this)
    python -m hh review [--reset]                 send the next vacancies judged not matching to Telegram
    python -m hh groups [add [QUERY] | remove ID] the Telegram groups that are read
    python -m hh login [--out DIR] [--telegram]   log in to hh.ru; the code is asked on the terminal
    python -m hh tg-setup                         guided setup of the Telegram account (api keys + login)
    python -m hh tg-login                         log the Telegram account in (Telethon), to read groups
"""
import argparse
import asyncio
import sys

from .auth import DEFAULT_AUTH_DIR, LoginError, login_from_env
from .config import ConfigError, load_env


# The other modules are imported inside the commands, so e.g. `login` works without Telethon installed.

def _scan(args):
    from . import scanner

    try:
        scanner.main()
    except ConfigError as e:
        sys.exit(f"error: {e}")
    except KeyboardInterrupt:
        pass


def _review(args):
    from . import commands

    load_env()
    try:
        print(commands.review(reset=args.reset))
    except ConfigError as e:
        sys.exit(f"error: {e}")


def _groups(args):
    from . import commands

    load_env()
    if args.action == "add":
        print(commands.groups_add(" ".join(args.query)))
    elif args.action == "remove":
        print(commands.groups_remove(args.chat_id))
    else:
        print(commands.groups_list())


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
        login_from_env(auth_dir=args.out, telegram=args.telegram)
    except (LoginError, ConfigError) as e:
        sys.exit(f"error: {e}")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m hh")
    sub = ap.add_subparsers(dest="command", required=True)

    def command(name, run, help):
        parser = sub.add_parser(name, help=help)
        parser.set_defaults(run=run)
        return parser

    command("scan", _scan, "scan every source, match against the CV, send the matches to Telegram")
    p = command("review", _review, "send the next vacancies judged not matching to Telegram")
    p.add_argument("--reset", action="store_true", help="start again from the newest")
    p = command("groups", _groups, "list, add or remove the Telegram groups that are read")
    actions = p.add_subparsers(dest="action")
    actions.add_parser("add", help="add a group; alone, list your account's groups").add_argument(
        "query", nargs="*", help="id, @username, link or part of the title")
    actions.add_parser("remove", help="stop reading a group").add_argument("chat_id", type=int)
    p = command("login", _login, "log in to hh.ru with an emailed code and save cookies/headers")
    p.add_argument("--out", default=DEFAULT_AUTH_DIR, help="output dir (default: ./auth)")
    p.add_argument("--telegram", action="store_true", help="ask for the code via Telegram, not on the terminal")
    command("tg-setup", _tg_setup, "guided setup: save TG_API_ID / TG_API_HASH to .env, log in, list your groups")
    command("tg-login", _tg_login, "log in the Telegram account that reads the vacancy groups (asks on the terminal)")

    args = ap.parse_args(argv)
    args.run(args)


if __name__ == "__main__":
    main()
