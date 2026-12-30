"""When scans run, and what one run does: scan (hh.ru, Habr Career, founditgulf, bayt) -> CV match -> send, then the same for Telegram."""
import asyncio
import logging
import os
import time
from datetime import datetime, timedelta, timezone

from . import scan as hhscan
from .config import ConfigError

log = logging.getLogger(__name__)

SCAN_TIMES = "06:00,10:00"  # daily scheduled scans, UTC
SCAN_MAX_SLEEP = 10 * 60  # re-check the schedule at least this often (a manual /check moves it)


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
    """Runs scans one at a time and reports the outcome to the admin.

    Each run is: scan -> report -> `match_fn` (blocking, run in a thread; returns a summary
    or "") -> report -> `send_fn` (async; sends the matches). The last two are optional and
    off unless given. The whole run counts as one scan: no second one starts meanwhile.
    `habr_scan_fn` (Habr Career), `fg_scan_fn` (founditgulf) and `bayt_scan_fn` (bayt.com), all blocking
    and returning a summary or "", are optional too and run in that order right after the hh.ru scan: their vacancies share the
    table, so the same matching and sending covers them.

    When the job sites are done, the Telegram groups get the same treatment: `tg_scan_fn`
    (async; returns a summary or "") -> `tg_match_fn` -> `tg_send_fn`, all optional. A failure
    in either half is reported and does not stop the other.
    """

    def __init__(self, bot, r, keys, admin_id, scan_fn=None, times=None,
                 match_fn=None, send_fn=None, tg_scan_fn=None, tg_match_fn=None, tg_send_fn=None,
                 habr_scan_fn=None, fg_scan_fn=None, bayt_scan_fn=None, clock=time.time):
        self.bot, self.r, self.keys, self.admin_id = bot, r, keys, admin_id
        self.scan_fn = scan_fn or (lambda: hhscan.run_job().summary())  # blocking; run in a thread
        self.habr_scan_fn = habr_scan_fn
        self.match_fn, self.send_fn = match_fn, send_fn
        self.fg_scan_fn, self.bayt_scan_fn = fg_scan_fn, bayt_scan_fn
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
            if self.habr_scan_fn is not None:
                await self._step("Habr Career", lambda: asyncio.to_thread(self.habr_scan_fn), failure="Habr Career scan")
            if self.fg_scan_fn is not None:
                await self._step(label, lambda: asyncio.to_thread(self.fg_scan_fn), failure="founditgulf scan")
            if self.bayt_scan_fn is not None:
                await self._step(label, lambda: asyncio.to_thread(self.bayt_scan_fn), failure="bayt scan")
            await self._match_and_send()
            await self._tg_scan_match_send()
        finally:
            self._busy = False

    async def _match_and_send(self):
        # Runs after a failed scan too: vacancies stored earlier may still be waiting.
        if self.match_fn is not None:
            await self._step("CV matching", lambda: asyncio.to_thread(self.match_fn))
        await self._send(self.send_fn, "vacancies")

    async def _tg_scan_match_send(self):
        # Same steps as for hh.ru, over the Telegram groups. Matching runs even when the scan
        # failed: messages stored earlier may still be waiting.
        if self.tg_scan_fn is not None:
            await self._step("Telegram", self.tg_scan_fn, failure="Telegram scan")
        if self.tg_match_fn is not None:
            await self._step("Telegram CV matching", lambda: asyncio.to_thread(self.tg_match_fn))
        await self._send(self.tg_send_fn, "Telegram vacancies")

    async def _step(self, name, call, failure=None):
        """Await `call()` and report its summary ('' = nothing to say); a failure is reported, not raised."""
        try:
            summary = await call()
            if summary:
                await self._tell(f"{name}: {summary}")
        except Exception as e:
            failure = failure or name
            log.exception("%s failed", failure)
            await self._tell(f"{failure} failed: {e}")

    async def _send(self, send_fn, what):
        if send_fn is None:
            return
        try:
            await send_fn()
        except Exception:
            log.exception("could not send the matching %s", what)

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
