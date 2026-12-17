"""CLI: `python -m hh login [--out DIR]`."""
import argparse
import sys

from .auth import DEFAULT_AUTH_DIR, LoginError, login


def main():
    ap = argparse.ArgumentParser(prog="python -m hh")
    sub = ap.add_subparsers(dest="command", required=True)
    p = sub.add_parser("login", help="log in with an emailed code and save cookies/headers")
    p.add_argument("--out", default=DEFAULT_AUTH_DIR, help="output dir (default: ./auth)")
    args = ap.parse_args()

    try:
        login(auth_dir=args.out)
    except LoginError as e:
        sys.exit(f"error: {e}")


if __name__ == "__main__":
    main()
