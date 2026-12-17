"""Authentication for hh.ru: log in with an emailed one-time code, persist and load credentials.

The flow mirrors what the site's own JavaScript does (see the HAR capture in ./hh-login):

    1. GET  /account/login          -> anonymous cookies, incl. the `_xsrf` token
    2. POST /account/otp_generate   -> hh.ru emails a 4-digit code
    3. POST /account/login/by_code  -> sets the `hhtoken` cookie

Both POSTs are multipart/form-data XHRs that echo `_xsrf` in the `X-Xsrftoken` header.

Credentials are stored as lists of {"name", "value", ...} dicts:
    <auth_dir>/cookies.json
    <auth_dir>/headers.json
"""
import json
import logging
import os
from pathlib import Path
from typing import Callable

import requests
from dotenv import load_dotenv

log = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_AUTH_DIR = PROJECT_ROOT / "auth"

BASE_URL = "https://hh.ru"
LOGIN_URL = f"{BASE_URL}/account/login?role=applicant&backurl=%2F&hhtmFrom=main"
OTP_GENERATE_URL = f"{BASE_URL}/account/otp_generate"
LOGIN_BY_CODE_URL = f"{BASE_URL}/account/login/by_code"

TIMEOUT = 30

# Headers of a top-level page navigation. Saved to headers.json and replayed by the
# client; the login XHRs add their own on top (see _xhr_headers).
BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:162.0) Gecko/20100101 Firefox/162.0",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "same-origin",
    "Sec-Fetch-User": "?1",
}


MAX_LOGIN_ATTEMPTS = 5


class LoginError(Exception):
    pass


class CodeRejectedError(LoginError):
    """hh.ru refused the code (wrong, expired, ...). Worth retrying with another one."""


def load_auth(auth_dir=DEFAULT_AUTH_DIR):
    """Return (cookies, headers) saved by login()."""
    auth_dir = Path(auth_dir)
    try:
        cookies = json.loads((auth_dir / "cookies.json").read_text(encoding="utf-8"))
        headers = json.loads((auth_dir / "headers.json").read_text(encoding="utf-8"))
    except FileNotFoundError as e:
        raise LoginError(f"{e.filename} not found - run `python -m hh login` first") from e
    return cookies, headers


def save_auth(cookies, headers, auth_dir=DEFAULT_AUTH_DIR):
    auth_dir = Path(auth_dir)
    auth_dir.mkdir(parents=True, exist_ok=True)
    for name, data in (("cookies.json", cookies), ("headers.json", headers)):
        path = auth_dir / name
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.chmod(path, 0o600)  # these are live credentials


def _xhr_headers(session):
    """Headers the login page's JavaScript sends with its AJAX calls."""
    xsrf = session.cookies.get("_xsrf")
    if not xsrf:
        raise LoginError("no _xsrf cookie after loading the login page (blocked or changed page?)")
    return {
        "Accept": "application/json",
        "X-Requested-With": "XMLHttpRequest",
        "X-Xsrftoken": xsrf,
        "X-hhtmSource": "account_login",
        "X-hhtmFrom": "main",
        "Origin": BASE_URL,
        "Referer": LOGIN_URL,
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-origin",
    }


def _post_form(session, url, fields):
    """POST `fields` as multipart/form-data (what the site sends) and return the JSON body."""
    # `files` with a None filename makes requests encode plain fields as multipart parts.
    response = session.post(
        url,
        files={k: (None, v) for k, v in fields.items()},
        headers=_xhr_headers(session),
        timeout=TIMEOUT,
    )
    log.info("POST %s -> %s", url, response.status_code)
    try:
        return response.json()
    except ValueError:
        raise LoginError(
            f"{url} returned {response.status_code} with a non-JSON body "
            "(anti-bot block? try again later or log in from a browser first)"
        ) from None


def _check_not_bot(data, step):
    if (data.get("hhcaptcha") or {}).get("isBot") or (data.get("recaptcha") or {}).get("isBot"):
        raise LoginError(f"hh.ru asked for a captcha at the '{step}' step - it treated this client as a bot")


def request_code(session, email):
    """Ask hh.ru to email a one-time code to `email`."""
    data = _post_form(session, OTP_GENERATE_URL, {
        "login": email,
        "otpType": "email",
        "operationType": "applicant_otp_auth",
        "authScenario": "APPLICANT_AUTH",
        "formatPhone": "true",
        "isSignupPage": "false",
        "loginTrustFlags": "",
        "captchaText": "",
    })
    _check_not_bot(data, "request code")
    if not data.get("success"):
        raise LoginError(f"hh.ru did not send the code: {data.get('key') or data}")
    return data


def submit_code(session, email, code):
    """Confirm the emailed code; on success the session holds the `hhtoken` cookie."""
    data = _post_form(session, LOGIN_BY_CODE_URL, {
        "username": email,
        "code": code,
        "operationType": "applicant_otp_auth",
        "backurl": f"{BASE_URL}/",
        "isApplicantSignup": "false",
        "remember": "true",
        "loginTrustFlags": "",
        "authScenario": "APPLICANT_AUTH",
    })
    _check_not_bot(data, "submit code")
    if not data.get("success"):
        key = (data.get("verification") or {}).get("key") or data.get("key") or data
        raise CodeRejectedError(f"code rejected: {key}")
    return data


def terminal_code(attempt, max_attempts, error):
    """Default `get_code`: ask on the terminal."""
    if error:
        print(f"Attempt {attempt - 1}/{max_attempts} failed: {error}")
    return input("Enter the code from the email: ")


def login(
    email=None,
    auth_dir=DEFAULT_AUTH_DIR,
    get_code: Callable[[int, int, "str | None"], str] = terminal_code,
    notify: "Callable[[str], None] | None" = None,
    max_attempts=MAX_LOGIN_ATTEMPTS,
):
    """Log in with an emailed one-time code and save cookies and headers.

    `email` defaults to HH_EMAIL from .env. Returns (cookies, headers).

    `get_code(attempt, max_attempts, last_error)` supplies the code; `last_error` is None on
    the first attempt, otherwise why the previous code failed. A rejected code is retried
    with a new one up to `max_attempts` times in total; any other failure ends the login.
    `notify(text)`, if given, is told when the login succeeds or finally fails.
    """
    notify = notify or (lambda text: None)
    load_dotenv(PROJECT_ROOT / ".env")
    email = (email or os.getenv("HH_EMAIL", "")).strip()
    if not email:
        raise LoginError("HH_EMAIL is not set in .env (add a line: HH_EMAIL=you@example.com)")

    try:
        cookies, headers = _login(email, get_code, max_attempts)
    except LoginError as e:
        notify(f"hh.ru login failed: {e}")
        raise
    save_auth(cookies, headers, auth_dir)
    message = f"Logged in. Saved {len(cookies)} cookies and {len(headers)} headers to {auth_dir}"
    print(message)
    notify("hh.ru login succeeded.")
    return cookies, headers


def _login(email, get_code, max_attempts):
    session = requests.Session()
    session.headers.update(BROWSER_HEADERS)

    response = session.get(LOGIN_URL, timeout=TIMEOUT)
    log.info("GET %s -> %s", LOGIN_URL, response.status_code)
    if response.status_code != 200:
        raise LoginError(f"login page returned HTTP {response.status_code}")

    print(f"Requesting login code for {email} ...")
    request_code(session, email)

    error = None
    for attempt in range(1, max_attempts + 1):
        code = get_code(attempt, max_attempts, error).strip()
        try:
            submit_code(session, email, code)
            break
        except CodeRejectedError as e:
            error = str(e)
            log.warning("login attempt %d/%d failed: %s", attempt, max_attempts, error)
    else:
        raise LoginError(f"giving up after {max_attempts} attempts; last error: {error}")

    if not any(c.name == "hhtoken" for c in session.cookies):
        raise LoginError("code accepted but no hhtoken cookie was set - login probably failed")

    cookies = [
        {"name": c.name, "value": c.value, "domain": c.domain, "path": c.path}
        for c in session.cookies
        if "hh.ru" in c.domain
    ]
    headers = [{"name": k, "value": v} for k, v in BROWSER_HEADERS.items()]
    return cookies, headers


def login_from_env(email=None, auth_dir=DEFAULT_AUTH_DIR, terminal=False, telegram=None):
    """`login()` with codes entered through Telegram when REDIS_URL is set, else on the terminal.

    `telegram=True` forces Telegram (for the bot, which must never block on stdin);
    `terminal=True` forces the terminal.
    """
    from . import bridge  # imported lazily so plain terminal use does not need redis running

    load_dotenv(PROJECT_ROOT / ".env")
    email = (email or os.getenv("HH_EMAIL", "")).strip()
    if telegram is None:
        telegram = not terminal and bridge.is_configured()
    if not telegram:
        return login(email, auth_dir)
    tg = bridge.TelegramBridge()
    return login(email, auth_dir, get_code=tg.code_getter(email), notify=tg.send)
