"""Telegram bot (aiogram 3): the admin's remote control for the hh.ru login.

* Every POLL_INTERVAL seconds a scheduled task drains the Redis outbox and sends each queued
  message to the admin. Messages that ask for a login code are remembered by Telegram message id.
* When the admin *replies* to such a message with a code, the code is pushed to Redis, where
  the blocked login process picks it up (see hh/bridge.py for the key layout).
* `/check` starts a scan of hh.ru (hh/scan.py); a second scheduled task starts one daily at each
  of SCAN_TIMES (06:00 and 10:00 UTC; HH_SCAN_TIMES overrides). The scan runs in a worker thread, so the bot keeps answering - which
  is what lets the admin send a login code while the scan waits for it.
* After every scan the new vacancies are checked against the CV by an LLM (hh/matcher.py) and
  the ones that match are sent to the admin, then marked as sent in the database. Each message
  also lists the company's contacts found on the internet (hh/contacts.py) and carries a short
  cover letter in Russian and English written by the LLM (hh/matcher.py).

* After the hh.ru part of a scan, the same pipeline runs over the unread messages of the Telegram
  groups (hh/tg.py, read with the owner's own account through Telethon; the groups are those in the
  Telegram folder TG_FOLDER plus any added by hand). Each new message goes through two LLM steps -
  is it a vacancy at all? then does that vacancy fit the CV? - and the matching ones are sent with
  the poster's contacts, the company's contacts from the internet and a cover letter.
  Groups are managed with `/groups`, `/addgroup`, `/delgroup`.

* `/review` pages through the vacancies the LLM judged *not* matching the CV, newest first, so
  the admin can double-check the verdicts. The position is kept in Redis; `/review reset` starts
  over from the newest.

Only messages from TG_ADMIN_ID are handled; everyone else is ignored.

Run:  python -m hh bot        (needs TG_BOT_TOKEN, TG_ADMIN_ID, REDIS_URL in .env)
"""
import asyncio
import json
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone

import redis.asyncio as aioredis
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import Message

from . import contacts as hhcontacts
from . import db
from . import matcher as hhmatcher
from . import scan as hhscan
from . import tg as hhtg
from .bridge import CODE_MSG_TTL, CODE_RE, DEFAULT_REDIS_URL, Keys

log = logging.getLogger(__name__)

POLL_INTERVAL = 10  # seconds
SCAN_TIMES = "06:00,10:00"  # daily scheduled scans, UTC
SCAN_MAX_SLEEP = 10 * 60  # re-check the schedule at least this often (a manual /check moves it)
MATCH_SEND_LIMIT = 50  # matches sent per run; the rest stay unsent and go out next time
MATCH_SEND_PAUSE = 1.0  # seconds between messages (Telegram throttles a chat to about 1/s)
TELEGRAM_TEXT_LIMIT = 4096
REVIEW_PAGE_SIZE = 5  # rejected vacancies shown per /review
REVIEW_PAUSE = 0.5  # seconds between those messages


TG_NOT_SET_UP = "Telegram groups are not set up: put TG_API_ID and TG_API_HASH in .env, then run `python -m hh tg-login`."


class ConfigError(Exception):
    pass


async def drain_outbox(bot, r, keys, admin_id):
    """Send every queued message to the admin. Returns how many were sent."""
    sent_count = 0
    while raw := await r.rpop(keys.outbox):
        item = json.loads(raw)
        try:
            sent = await bot.send_message(admin_id, item["text"])
        except Exception:
            log.exception("could not send a message to the admin; will retry")
            await r.rpush(keys.outbox, raw)  # back to the front of the queue (we RPOP from the right)
            break
        if item.get("expects_code"):
            await r.set(keys.code_msg(sent.message_id), "1", ex=CODE_MSG_TTL)
        sent_count += 1
    return sent_count


async def poll_outbox(bot, r, keys, admin_id, interval=POLL_INTERVAL):
    """The scheduled task: check Redis every `interval` seconds, forever."""
    while True:
        try:
            await drain_outbox(bot, r, keys, admin_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("outbox poll failed")
        await asyncio.sleep(interval)


def _money(v):
    if v.salary_from is None and v.salary_to is None:
        return "salary not specified"
    low, high = v.salary_from, v.salary_to
    amount = f"{low:,} - {high:,}" if low and high and low != high else f"{(low or high):,}"
    return " ".join(x for x in (amount.replace(",", " "), v.salary_currency, "gross" if v.salary_gross else None) if x)


def _facts(v):
    """Title, company, pay and date of a vacancy, one per line."""
    facts = [
        v.title or f"Vacancy {v.id}",
        " · ".join(x for x in (v.employer_name, v.area) if x),
        " · ".join(x for x in (_money(v), ", ".join(v.work_formats or []).lower()) if x),
        f"published {v.published_at:%Y-%m-%d}" if v.published_at else "",
    ]
    return "\n".join(x for x in facts if x)


def format_contacts(contacts):
    """The 'company contacts' block; '' when contact search is off (None)."""
    if contacts is None:
        return ""
    lines = contacts.lines()
    return "Company contacts:\n" + "\n".join(lines) if lines else "Company contacts: nothing found online"


def format_cover_letter(letter):
    """The 'cover letter' block from (russian, english); '' when there is none."""
    if not letter:
        return ""
    ru, en = letter
    return f"Сопроводительное письмо (RU):\n{ru}\n\nCover letter (EN):\n{en}"


def format_match(v, contacts=None, letter=None):
    """Telegram text (plain, no markup) for a vacancy that matches the CV.

    `contacts` (hh.contacts.Contacts) adds what was found on the internet about the company;
    `letter` is a (russian, english) cover letter. The letter goes last and is dropped
    when the text would not fit into one Telegram message.
    """
    score = f"{v.match_score}/100" if v.match_score is not None else "match"
    groups = [_facts(v), f"{score}: {v.match_reason or ''}".strip(), format_contacts(contacts), v.url]
    text = "\n\n".join(g for g in groups if g)[:TELEGRAM_TEXT_LIMIT]
    letter_text = format_cover_letter(letter)
    if letter_text and len(text) + 2 + len(letter_text) <= TELEGRAM_TEXT_LIMIT:
        text += "\n\n" + letter_text
    return text


POST_EXCERPT = 700  # characters of the original Telegram post shown in a message


def format_post_contacts(v):
    """Ways to reach the poster, from the post itself and the sender; '' when there are none."""
    found = v.contacts or {}
    items = list(found.get("handles", []))
    if v.sender and v.sender not in items:
        items.insert(0, v.sender)
    items += found.get("emails", []) + found.get("phones", []) + found.get("links", [])
    return "Contacts in the post: " + ", ".join(items) if items else ""


def format_tg_match(v, contacts=None, letter=None):
    """Telegram text for a matching vacancy found in a Telegram group (see `format_match`)."""
    score = f"{v.match_score}/100" if v.match_score is not None else "match"
    excerpt = (v.text or "").strip()
    if len(excerpt) > POST_EXCERPT:
        excerpt = excerpt[:POST_EXCERPT].rstrip() + "..."
    head = "\n".join(x for x in (v.title or "Vacancy from Telegram", v.employer_name or "",
                                 f"in {v.chat_title}" if v.chat_title else "") if x)
    groups = [head, f"{score}: {v.match_reason or ''}".strip(), excerpt, format_post_contacts(v),
              format_contacts(contacts), v.url or ""]
    text = "\n\n".join(g for g in groups if g)[:TELEGRAM_TEXT_LIMIT]
    letter_text = format_cover_letter(letter)
    if letter_text and len(text) + 2 + len(letter_text) <= TELEGRAM_TEXT_LIMIT:
        text += "\n\n" + letter_text
    return text


def format_rejected(v):
    """Telegram text for a vacancy the LLM judged not matching the CV, with its reason."""
    score = f"not matching, {v.match_score}/100" if v.match_score is not None else "not matching"
    groups = [_facts(v), f"{score}: {v.match_reason or 'no reason recorded'}", v.url]
    return "\n\n".join(g for g in groups if g)[:TELEGRAM_TEXT_LIMIT]


async def read_review_cursor(r, keys):
    """Where /review stopped: `(datetime, id)`, or None to start from the newest."""
    raw = await r.get(keys.review_cursor)
    if not raw:
        return None
    try:
        data = json.loads(raw)
        return datetime.fromisoformat(data["at"]), int(data["id"])
    except (ValueError, KeyError, TypeError):
        log.warning("ignoring a broken review cursor: %r", raw)
        return None


async def review_rejected(bot, r, keys, admin_id, session_factory=None, size=REVIEW_PAGE_SIZE,
                          pause=REVIEW_PAUSE, restart=False):
    """Send the next page of not-matching vacancies, newest to oldest, and move the cursor.

    The cursor advances only past messages Telegram accepted. Returns a status line for the admin.
    """
    factory = session_factory or db.Session
    if restart:
        await r.delete(keys.review_cursor)
    after = await read_review_cursor(r, keys)

    def load():
        with factory() as session:
            return db.rejected_page(session, after, size)

    page, remaining = await asyncio.to_thread(load)
    if not page:
        if after is None:
            return "No rejected vacancies yet."
        return "That was the last one. /review reset starts again from the newest."
    for i, vacancy in enumerate(page):
        try:
            await bot.send_message(admin_id, format_rejected(vacancy))
        except Exception:
            log.exception("could not send vacancy %s for review", vacancy.id)
            return "Could not send a vacancy; /review continues from there."
        at, vid = db.review_position(vacancy)
        await r.set(keys.review_cursor, json.dumps({"at": at.isoformat(), "id": vid}))
        if pause and i < len(page) - 1:
            await asyncio.sleep(pause)
    return f"{remaining} older not matching left. /review for more." if remaining else \
        "That was the last one. /review reset starts again from the newest."


async def send_matches(bot, admin_id, session_factory=None, limit=MATCH_SEND_LIMIT, pause=MATCH_SEND_PAUSE,
                       letter_fn=None):
    """Send matching vacancies the admin has not seen yet, and mark each as sent once Telegram took it.

    `letter_fn(vacancy)` (blocking; run in a thread) returns a (russian, english) cover letter
    for the message; without it, or when it fails, the vacancy is sent without a letter.

    Returns how many were sent. After a failed send it stops: the rest stays unsent and is
    picked up by the next run (which also covers matches that failed to send earlier).
    """
    factory = session_factory or db.Session

    def load():
        with factory() as session:
            return db.unsent_matches(session, limit)

    def compose(vacancy):
        """Message text, with the company's contacts searched for on the internet (blocking)."""
        try:
            contacts = hhcontacts.contacts_for_vacancy(factory, vacancy.id)
        except Exception:
            log.exception("contact search failed for vacancy %s; sending without contacts", vacancy.id)
            contacts = None
        letter = None
        if letter_fn is not None:
            try:
                letter = letter_fn(vacancy)
            except Exception:
                log.exception("cover letter failed for vacancy %s; sending without it", vacancy.id)
        return format_match(vacancy, contacts, letter)

    def mark(vacancy_id):
        with factory() as session:
            db.mark_sent(session, vacancy_id)
            session.commit()

    sent = 0
    for vacancy in await asyncio.to_thread(load):
        text = await asyncio.to_thread(compose, vacancy)
        try:
            await bot.send_message(admin_id, text)
        except Exception:
            log.exception("could not send vacancy %s to the admin; will retry next run", vacancy.id)
            break
        await asyncio.to_thread(mark, vacancy.id)
        sent += 1
        if pause:
            await asyncio.sleep(pause)
    return sent


async def send_tg_matches(bot, admin_id, session_factory=None, limit=MATCH_SEND_LIMIT, pause=MATCH_SEND_PAUSE,
                          letter_fn=None):
    """`send_matches` for vacancies found in Telegram groups; returns how many were sent."""
    factory = session_factory or db.Session

    def load():
        with factory() as session:
            return db.unsent_tg_matches(session, limit)

    def compose(vacancy):
        try:
            contacts = hhcontacts.contacts_for_tg_vacancy(factory, vacancy.id)
        except Exception:
            log.exception("contact search failed for Telegram vacancy %s; sending without contacts", vacancy.id)
            contacts = None
        letter = None
        if letter_fn is not None:
            try:
                letter = letter_fn(vacancy)
            except Exception:
                log.exception("cover letter failed for Telegram vacancy %s; sending without it", vacancy.id)
        return format_tg_match(vacancy, contacts, letter)

    def mark(vacancy_id):
        with factory() as session:
            db.mark_tg_sent(session, vacancy_id)
            session.commit()

    sent = 0
    for vacancy in await asyncio.to_thread(load):
        text = await asyncio.to_thread(compose, vacancy)
        try:
            await bot.send_message(admin_id, text)
        except Exception:
            log.exception("could not send Telegram vacancy %s to the admin; will retry next run", vacancy.id)
            break
        await asyncio.to_thread(mark, vacancy.id)
        sent += 1
        if pause:
            await asyncio.sleep(pause)
    return sent


def _match_job():
    """Blocking: judge new vacancies; '' when there was nothing to do (no message needed)."""
    result = hhmatcher.run_job()
    return result.summary() if result.evaluated or result.failed else ""


def _tg_match_job():
    """Blocking: sort new Telegram messages (vacancy or not), then match the vacancies; '' when there was nothing to do."""
    return hhmatcher.run_tg_job().summary()


async def _tg_scan(tg):
    """Read the Telegram groups; '' (no message) when there are none to read."""
    result = await tg.scan()
    return result.summary() if result.groups else ""


def parse_scan_times(text):
    """`"06:00,10:00"` -> sorted `datetime.time`s (UTC)."""
    try:
        times = {datetime.strptime(part.strip(), "%H:%M").time() for part in text.split(",")}
    except ValueError:
        raise ConfigError(f"HH_SCAN_TIMES must be a list of UTC times like {SCAN_TIMES}, got {text!r}") from None
    return tuple(sorted(times))


def scan_times():
    return parse_scan_times(os.getenv("HH_SCAN_TIMES") or SCAN_TIMES)


def surrounding_slots(times, now):
    """The last scheduled time at or before `now` and the first one after it (unix times)."""
    today = datetime.fromtimestamp(now, timezone.utc).date()
    slots = [
        datetime.combine(today + timedelta(days=days), t, timezone.utc).timestamp()
        for days in (-1, 0, 1) for t in times
    ]
    return max(s for s in slots if s <= now), min(s for s in slots if s > now)


class Scanner:
    """Runs hh.ru scans one at a time and reports the outcome to the admin.

    Each run is: scan -> report -> `match_fn` (blocking, run in a thread; returns a summary
    or "") -> report -> `send_fn` (async; sends the matches). The last two are optional and
    off unless given. The whole run counts as one scan: no second one starts meanwhile.

    When the hh.ru part is done, the Telegram groups get the same treatment: `tg_scan_fn`
    (async; returns a summary or "") -> `tg_match_fn` -> `tg_send_fn`, all optional. A failure
    in either half is reported and does not stop the other.
    """

    def __init__(self, bot, r, keys, admin_id, scan_fn=None, times=None,
                 match_fn=None, send_fn=None, tg_scan_fn=None, tg_match_fn=None, tg_send_fn=None,
                 clock=time.time):
        self.bot, self.r, self.keys, self.admin_id = bot, r, keys, admin_id
        self.scan_fn = scan_fn or (lambda: hhscan.run_job().summary())  # blocking; run in a thread
        self.match_fn, self.send_fn = match_fn, send_fn
        self.tg_scan_fn, self.tg_match_fn, self.tg_send_fn = tg_scan_fn, tg_match_fn, tg_send_fn
        self.times = times or parse_scan_times(SCAN_TIMES)
        self.clock = clock
        self._busy = False
        self._tasks = set()  # strong references, so running scans are not garbage collected

    @property
    def running(self):
        return self._busy

    def spawn(self, label):
        """Start a scan in the background. Returns False if one is already running."""
        if self._busy:
            return False
        self._busy = True  # set before any await, so a second /check cannot slip in
        task = asyncio.create_task(self._run(label))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return True

    async def run(self, label="Scan"):
        """Run one scan, wait for it, and report. Does nothing if one is already running."""
        if self._busy:
            return
        self._busy = True
        await self._run(label)

    async def _run(self, label):
        started = self.clock()
        try:
            try:
                text = f"{label}: " + await asyncio.to_thread(self.scan_fn)
            except Exception as e:
                log.exception("scan failed")
                text = f"{label} failed: {e}"
            # The start time, so a scan still running at a scheduled time does not count for it.
            # Recorded even after a failure (a broken scan must not be retried every few
            # minutes), and before `_busy` is cleared so the scheduler cannot see a stale time.
            try:
                await self.r.set(self.keys.last_scan, str(started))
            except Exception:
                log.exception("could not record the scan time")
            await self._tell(text)
            await self._match_and_send()
            await self._tg_scan_match_send()
        finally:
            self._busy = False

    async def _match_and_send(self):
        # Runs after a failed scan too: vacancies stored earlier may still be waiting.
        if self.match_fn is not None:
            try:
                summary = await asyncio.to_thread(self.match_fn)
                if summary:
                    await self._tell(f"CV matching: {summary}")
            except Exception as e:
                log.exception("CV matching failed")
                await self._tell(f"CV matching failed: {e}")
        if self.send_fn is not None:
            try:
                await self.send_fn()
            except Exception:
                log.exception("could not send the matching vacancies")

    async def _tg_scan_match_send(self):
        # Same steps as for hh.ru, over the Telegram groups. Matching runs even when the scan
        # failed: messages stored earlier may still be waiting.
        if self.tg_scan_fn is not None:
            try:
                summary = await self.tg_scan_fn()
                if summary:
                    await self._tell(f"Telegram: {summary}")
            except Exception as e:
                log.exception("Telegram scan failed")
                await self._tell(f"Telegram scan failed: {e}")
        if self.tg_match_fn is not None:
            try:
                summary = await asyncio.to_thread(self.tg_match_fn)
                if summary:
                    await self._tell(f"Telegram CV matching: {summary}")
            except Exception as e:
                log.exception("Telegram CV matching failed")
                await self._tell(f"Telegram CV matching failed: {e}")
        if self.tg_send_fn is not None:
            try:
                await self.tg_send_fn()
            except Exception:
                log.exception("could not send the matching Telegram vacancies")

    async def _tell(self, text):
        try:
            await self.bot.send_message(self.admin_id, text)
        except Exception:
            log.exception("could not report to the admin")

    async def seconds_until_due(self):
        last = await self.r.get(self.keys.last_scan)
        if last is None:
            return 0.0  # never ran: scan right away
        now = self.clock()
        previous, upcoming = surrounding_slots(self.times, now)
        if float(last) < previous:
            return 0.0  # no scan since the last scheduled time (e.g. the bot was down then)
        return upcoming - now


async def scheduled_scans(scanner, max_sleep=SCAN_MAX_SLEEP, error_delay=60):
    """The second scheduled task: start a scan at each of the daily `scanner.times`."""
    while True:
        try:
            if scanner.running:
                await asyncio.sleep(1)
                continue
            due = await scanner.seconds_until_due()
            if due <= 0:
                await scanner.run("Scheduled scan")
            else:
                await asyncio.sleep(min(due, max_sleep))
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("scan scheduler failed")
            await asyncio.sleep(error_delay)


def format_groups(groups):
    lines = []
    for g in groups:
        state = "" if g.enabled else " (disabled)"
        when = f"last read {g.last_scanned_at:%Y-%m-%d %H:%M} UTC" if g.last_scanned_at else "not read yet"
        lines.append(f"{g.title or g.username or g.chat_id}{state}\n  id {g.chat_id}, {when}")
    return "\n".join(lines)


def format_candidates(found):
    return "\n".join(f"{g.title}: {g.chat_id}" + (f" (@{g.username})" if g.username else "") for g in found)


def build_router(r, keys, admin_id, scanner=None, tg=None, session_factory=None):
    """`tg` is a `hh.tg.TgSource`; without it the group commands say Telegram is not set up."""
    factory = session_factory or db.Session

    router = Router()
    router.message.filter(F.from_user.id == admin_id)

    @router.message(Command("check"))
    async def on_check(message: Message):
        if scanner is None:
            await message.reply("Scanning is not configured.")
        elif scanner.spawn("Scan"):
            await message.reply(
                "Scan started. I'll report when it is done, then check the new vacancies against "
                "your CV and send the ones that match (and ask for a login code if needed)."
            )
        else:
            await message.reply("A scan is already running.")

    @router.message(Command("review"))
    async def on_review(message: Message, command: CommandObject):
        restart = (command.args or "").strip().lower() == "reset"
        status = await review_rejected(message.bot, r, keys, admin_id, restart=restart)
        await message.reply(status)

    @router.message(Command("groups"))
    async def on_groups(message: Message):
        def load():
            with factory() as session:
                return db.tg_groups(session)

        groups = await asyncio.to_thread(load)
        if not groups:
            await message.reply("No Telegram groups are searched yet. /addgroup <title, @username, link or id> adds one; "
                                "/addgroup alone lists the groups your account is in.")
        else:
            await message.reply(f"Searched Telegram groups:\n{format_groups(groups)}")

    @router.message(Command("addgroup"))
    async def on_addgroup(message: Message, command: CommandObject):
        if tg is None:
            await message.reply(TG_NOT_SET_UP)
            return
        query = (command.args or "").strip()
        try:
            if not query:
                listed = await tg.dialogs()
                await message.reply(
                    "Your groups and channels (first %d):\n%s\n\n/addgroup <id or part of the title> adds one."
                    % (len(listed), format_candidates(listed)) if listed else "Your account is in no groups or channels.")
                return
            added, found = await tg.add_group(query)
        except Exception as e:
            log.exception("/addgroup failed")
            await message.reply(f"Could not look that up: {e}")
            return
        if added:
            note = " It is a bot chat: its messages are read, but never marked as read." if added.is_bot else ""
            await message.reply(f"Added: {added.title} ({added.chat_id}). It is read on the next /check.{note}")
        elif not found:
            await message.reply("No group or channel of your account matches that. Try /addgroup alone to see them.")
        else:
            await message.reply(f"{len(found)} match, be more specific (send the id):\n{format_candidates(found[:15])}")

    @router.message(Command("delgroup"))
    async def on_delgroup(message: Message, command: CommandObject):
        arg = (command.args or "").strip()
        if not re.fullmatch(r"-?\d+", arg):
            await message.reply("Usage: /delgroup <id> (ids are in /groups).")
            return

        def disable():
            with factory() as session:
                done = db.disable_tg_group(session, int(arg))
                session.commit()
                return done

        if await asyncio.to_thread(disable):
            await message.reply("Disabled: it is no longer read, even if it is in your Telegram folder. "
                                "Vacancies already found there stay. /addgroup <id> turns it back on.")
        else:
            await message.reply("No such group. See /groups.")

    @router.message(F.reply_to_message, F.text)
    async def on_reply(message: Message):
        if not await r.exists(keys.code_msg(message.reply_to_message.message_id)):
            await message.reply("That message is not a code request. Reply to the latest one.")
            return
        code = message.text.strip()
        if not CODE_RE.match(code):
            await message.reply("A code is 4-8 digits. Reply to the request again with just the code.")
            return
        if not await r.exists(keys.waiting):
            await message.reply("No login is waiting for a code right now.")
            return
        await r.rpush(keys.codes, code)
        await message.reply("Code received, trying to log in...")

    @router.message()
    async def on_other(message: Message):
        await message.reply("Send /check to scan hh.ru and your Telegram groups, /review to look through the vacancies that did not match your CV, or /groups to manage the Telegram groups. To enter a login code, reply to the message that asks for it.")

    return router


def read_config():
    token = os.getenv("TG_BOT_TOKEN", "").strip()
    admin = os.getenv("TG_ADMIN_ID", "").strip()
    if not token:
        raise ConfigError("TG_BOT_TOKEN is not set in .env")
    if not admin.lstrip("-").isdigit():
        raise ConfigError("TG_ADMIN_ID is not set in .env (your numeric Telegram user id)")
    return token, int(admin), os.getenv("REDIS_URL") or DEFAULT_REDIS_URL


async def run():
    token, admin_id, redis_url = read_config()
    r = aioredis.from_url(redis_url, decode_responses=True)
    keys = Keys()
    bot = Bot(token)
    db.init_db()
    tg = hhtg.TgSource() if hhtg.configured() else None  # the Telegram groups part is optional
    tg_steps = {} if tg is None else dict(
        tg_scan_fn=lambda: _tg_scan(tg),
        tg_match_fn=_tg_match_job,
        tg_send_fn=lambda: send_tg_matches(bot, admin_id, letter_fn=hhmatcher.cover_letter_for_post),
    )
    scanner = Scanner(
        bot, r, keys, admin_id, times=scan_times(),
        match_fn=_match_job,
        send_fn=lambda: send_matches(bot, admin_id, letter_fn=hhmatcher.cover_letter_for),
        **tg_steps,
    )
    dp = Dispatcher()
    dp.include_router(build_router(r, keys, admin_id, scanner, tg))

    background = []

    @dp.startup()
    async def start_tasks():
        background.append(asyncio.create_task(poll_outbox(bot, r, keys, admin_id)))
        background.append(asyncio.create_task(scheduled_scans(scanner)))
        log.info(
            "bot started; polling Redis every %ss, scanning daily at %s UTC",
            POLL_INTERVAL, ", ".join(f"{t:%H:%M}" for t in scanner.times),
        )

    @dp.shutdown()
    async def stop_tasks():
        for task in background:
            task.cancel()

    try:
        await dp.start_polling(bot)
    finally:
        await r.aclose()
        await bot.session.close()


def main():
    from dotenv import load_dotenv

    from .auth import PROJECT_ROOT

    load_dotenv(PROJECT_ROOT / ".env")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    asyncio.run(run())
