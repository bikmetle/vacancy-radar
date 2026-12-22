"""CLI:
    python -m hh login [--out DIR] [--terminal]   log in; the code is asked through Telegram
                                                  when REDIS_URL is set, else on the terminal
    python -m hh bot                              run the Telegram bot
    python -m hh tg-setup                         guided setup of the Telegram account (api keys + login)
    python -m hh tg-login                         log the Telegram account in (Telethon), to read groups
"""
import argparse
import sys

from .auth import DEFAULT_AUTH_DIR, LoginError, login_from_env


def main():
    ap = argparse.ArgumentParser(prog="python -m hh")
    sub = ap.add_subparsers(dest="command", required=True)
    p = sub.add_parser("login", help="log in with an emailed code and save cookies/headers")
    p.add_argument("--out", default=DEFAULT_AUTH_DIR, help="output dir (default: ./auth)")
    p.add_argument("--terminal", action="store_true", help="ask for the code on the terminal, not via Telegram")
    sub.add_parser("bot", help="run the Telegram bot (relays login codes from the admin)")
    sub.add_parser("tg-setup", help="guided setup: save TG_API_ID / TG_API_HASH to .env, log in, list your groups")
    sub.add_parser("tg-login", help="log in the Telegram account that reads the vacancy groups (asks on the terminal)")
    args = ap.parse_args()

    if args.command == "bot":
        from . import bot  # imported here so `login` works without aiogram installed

        try:
            bot.main()
        except bot.ConfigError as e:
            sys.exit(f"error: {e}")
        except KeyboardInterrupt:
            pass
        return

    if args.command == "tg-setup":
        from . import tg_setup

        try:
            tg_setup.main()
        except (KeyboardInterrupt, EOFError):
            print("\nCancelled.")
        except Exception as e:
            sys.exit(f"error: {e}")
        return

    if args.command == "tg-login":
        import asyncio

        from dotenv import load_dotenv

        from . import tg
        from .auth import PROJECT_ROOT

        load_dotenv(PROJECT_ROOT / ".env")
        try:
            asyncio.run(tg.login())
        except tg.TgConfigError as e:
            sys.exit(f"error: {e}")
        except KeyboardInterrupt:
            pass
        return

    try:
        login_from_env(auth_dir=args.out, terminal=args.terminal)
    except LoginError as e:
        sys.exit(f"error: {e}")


if __name__ == "__main__":
    main()
