"""The program's main process: one scan of every source, then exit. Cron starts it.

    hh.ru, Habr Career, founditgulf, bayt  ->  CV match  ->  send the matches
    Telegram groups  ->  is it a vacancy?  ->  CV match  ->  send the matches
    report to the admin what happened

A step that fails is reported and does not stop the others. A lock file keeps a second scan from
starting while one is running.

Run:  python -m hh scan
"""
import asyncio
import fcntl
import logging
import os
from contextlib import contextmanager

from . import bayt, db, foundit, habr, matcher, tg
from . import scan as hhscan
from .botapi import BotAPI
from .config import PROJECT_ROOT, env_flag, load_env
from .delivery import send_matches, send_tg_matches
from .messages import TELEGRAM_TEXT_LIMIT

log = logging.getLogger(__name__)

LOCK_PATH = PROJECT_ROOT / "logs" / "scan.lock"


class AlreadyRunning(Exception):
    pass


@contextmanager
def lock(path=None):
    """Hold the lock of the one running scan; AlreadyRunning if another process has it."""
    path = path or LOCK_PATH
    path.parent.mkdir(exist_ok=True)
    with open(path, "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise AlreadyRunning from None
        yield  # released when the file is closed


def site_scans():
    """(start of the report line, name in a failure line, blocking job) for every enabled job site."""
    sites = [("", "hh.ru scan", lambda: hhscan.run_job().summary())]
    if env_flag("HABR_SCAN"):
        sites.append(("Habr Career: ", "Habr Career scan", lambda: habr.run_job().summary()))
    if env_flag("FG_SCAN"):
        sites.append(("", "founditgulf scan", lambda: foundit.run_job().summary()))
    if os.getenv("BAYT_SCAN", "").strip() == "1":  # opt-in, unlike the others (see hh/bayt.py)
        sites.append(("", "bayt scan", lambda: bayt.run_job().summary()))
    return sites


def match_job():
    """Judge new vacancies; '' when there was nothing to do."""
    result = matcher.run_job()
    return result.summary() if result.evaluated or result.failed else ""


def tg_match_job():
    """Sort new Telegram messages (vacancy or not), then match the vacancies; '' when there was nothing to do."""
    return matcher.run_tg_job().summary()


async def tg_scan_job(source):
    """Read the Telegram groups; '' when there are none to read."""
    result = await source.scan()
    return result.summary() if result.groups else ""


async def scan_once(sites, match_fn=None, send_fn=None, tg_scan_fn=None, tg_match_fn=None, tg_send_fn=None):
    """Run every step in order and return the lines of the report.

    `sites` is what `site_scans()` returns. The `*_match_fn` are blocking and return a summary or
    "". `tg_scan_fn` is async and returns the same; the `*_send_fn` are async and return how many
    vacancies they sent. All but `sites` are optional.
    """
    report = []

    async def step(prefix, failure, call):
        try:
            summary = await call()
            if summary:
                report.append(f"{prefix}{summary}")
        except Exception as e:
            log.exception("%s failed", failure)
            report.append(f"{failure} failed: {e}")

    async def sent(send, what):
        count = await send()
        return f"Sent {count} {what}." if count else ""

    for prefix, failure, job in sites:
        await step(prefix, failure, lambda: asyncio.to_thread(job))
    # Matching and sending run after failed scans too: what was stored earlier may still be waiting.
    if match_fn is not None:
        await step("CV matching: ", "CV matching", lambda: asyncio.to_thread(match_fn))
    if send_fn is not None:
        await step("", "Sending the matching vacancies", lambda: sent(send_fn, "vacancies"))
    if tg_scan_fn is not None:
        await step("Telegram: ", "Telegram scan", tg_scan_fn)
    if tg_match_fn is not None:
        await step("Telegram CV matching: ", "Telegram CV matching", lambda: asyncio.to_thread(tg_match_fn))
    if tg_send_fn is not None:
        await step("", "Sending the matching Telegram vacancies", lambda: sent(tg_send_fn, "Telegram vacancies"))
    return report


async def run(bot):
    """One full scan as configured in .env, ending with the report to the admin."""
    tg_steps = {}
    if tg.configured():  # the Telegram groups part is optional
        source = tg.TgSource()
        tg_steps = dict(
            tg_scan_fn=lambda: tg_scan_job(source),
            tg_match_fn=tg_match_job,
            tg_send_fn=lambda: send_tg_matches(bot, bot.admin_id, letter_fn=matcher.cover_letter_for_post),
        )
    report = await scan_once(
        site_scans(), match_fn=match_job,
        send_fn=lambda: send_matches(bot, bot.admin_id, letter_fn=matcher.cover_letter_for),
        **tg_steps,
    )
    for line in report:
        log.info("report: %s", line)
    bot.notify("\n".join(report)[:TELEGRAM_TEXT_LIMIT])


def main():
    load_env()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    bot = BotAPI.from_env()
    try:
        with lock():
            db.init_db()
            asyncio.run(run(bot))
    except AlreadyRunning:
        log.warning("a scan is already running - nothing to do")
