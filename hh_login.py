"""Log in to hh.ru (email + one-time code) and save cookies and headers.

The email comes from .env (HH_EMAIL). hh.ru emails a 4-digit code; type it into
this terminal when asked. A real Chrome is driven because the login endpoints
need X-GIB-* anti-bot tokens that only the page's JavaScript can produce.

Output (list of {"name", "value"} like auto-apply.py expects, plus extras):
    auth/cookies.json
    auth/headers.json

Usage:
    .venv/bin/python hh_login.py [--headless] [--out auth]
"""
import argparse
import json
import os
import sys
from pathlib import Path

from dotenv import load_dotenv
from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import sync_playwright

BASE_DIR = Path(__file__).resolve().parent
LOGIN_URL = "https://hh.ru/account/login?role=applicant&backurl=%2F&hhtmFrom=main"
HOME_URL = "https://hh.ru/"

# Candidates for the code input; the first one present on the page is used.
CODE_INPUT_SELECTORS = [
    '[data-qa="applicant-login-input-otp"]',
    '[data-qa="magritte-pincode-input-field"]',
    '[data-qa="account-login-code-input"]',
]


def fail(msg):
    sys.exit(f"error: {msg}")


def request_code(page, email):
    page.goto(LOGIN_URL, wait_until="domcontentloaded")
    page.click('[data-qa="submit-button"]')  # "Я ищу работу" -> "Войти"
    page.click('[data-qa="credential-type-email"]', force=True)
    page.fill('[data-qa="applicant-login-input-email"]', email)
    page.click('[data-qa="submit-button"]')  # "Дальше" -> sends the code


def enter_code(page, code):
    selector = ", ".join(CODE_INPUT_SELECTORS)
    try:
        page.wait_for_selector(selector, timeout=120_000)  # time to solve a captcha
    except PWTimeout:
        fail("code input did not appear (captcha or changed page?)")
    page.locator(selector).first.click()
    # Works for both a single field and a split pin-code widget.
    page.keyboard.type(code, delay=80)
    # The form normally submits on the last digit; press Enter in case it doesn't.
    page.keyboard.press("Enter")


def save(out_dir, context, headers):
    out_dir.mkdir(parents=True, exist_ok=True)
    cookies = [c for c in context.cookies() if "hh.ru" in c["domain"]]
    (out_dir / "cookies.json").write_text(
        json.dumps(cookies, ensure_ascii=False, indent=2)
    )
    (out_dir / "headers.json").write_text(
        json.dumps(headers, ensure_ascii=False, indent=2)
    )
    for f in ("cookies.json", "headers.json"):
        os.chmod(out_dir / f, 0o600)  # these are live credentials
    return cookies


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--headless", action="store_true")
    ap.add_argument("--out", default="auth", help="output dir (default: auth)")
    args = ap.parse_args()

    load_dotenv(BASE_DIR / ".env")
    email = os.getenv("HH_EMAIL", "").strip()
    if not email:
        fail("HH_EMAIL is not set in .env (add a line: HH_EMAIL=you@example.com)")
    out_dir = (BASE_DIR / args.out).resolve()

    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome", headless=args.headless)
        context = browser.new_context(locale="ru-RU")
        page = context.new_page()

        print(f"Requesting login code for {email} ...")
        request_code(page, email)
        code = input("Enter the code from the email: ").strip()
        enter_code(page, code)

        try:
            page.wait_for_url(lambda u: "/account/login" not in u, timeout=30_000)
        except PWTimeout:
            fail("still on the login page - wrong code or captcha")

        # A plain navigation gives us the headers a logged-in browser sends.
        response = page.goto(HOME_URL, wait_until="domcontentloaded")
        sent = response.request.all_headers()
        headers = [
            {"name": k, "value": v}
            for k, v in sent.items()
            if not k.startswith(":") and k.lower() != "cookie"
        ]

        cookies = save(out_dir, context, headers)
        browser.close()

    names = {c["name"] for c in cookies}
    if "hhtoken" not in names:
        fail(f"saved {len(cookies)} cookies but no hhtoken - login probably failed")
    print(f"Logged in. Saved {len(cookies)} cookies and {len(headers)} headers to {out_dir}")


if __name__ == "__main__":
    main()
