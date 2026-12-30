"""One scan of hh.ru: walk the search results and store vacancies we have not seen before.

    search pages  ->  ids  ->  skip the ones already in the DB  ->  fetch + upsert the rest

Matching against the CV and applying are separate steps; new rows are left with
`is_matching = NULL` so `db.pending_match()` picks them up.
"""
import logging
import os
import time
from dataclasses import dataclass

from . import db
from .client import DEFAULT_SEARCH, HH, VacancyIdsNotFoundError

log = logging.getLogger(__name__)

DEFAULT_MAX_PAGES = 10
DEFAULT_DELAY = 0.5  # seconds between vacancy page requests


@dataclass
class ScanResult:
    pages: int = 0
    found: int = 0
    new: int = 0
    known: int = 0
    failed: int = 0
    pending_match: int = 0
    seconds: float = 0.0
    source: str = "hh.ru"

    def summary(self):
        return (
            f"{self.source} scan finished in {self.seconds:.0f}s: {self.pages} pages, "
            f"{self.found} vacancies found, {self.new} new, {self.known} already known, "
            f"{self.failed} failed. {self.pending_match} waiting for CV match."
        )


def scan(hh, session_factory=None, max_pages=DEFAULT_MAX_PAGES, delay=DEFAULT_DELAY,
         search=None, sleep=time.sleep, source="hh.ru"):
    """Store new vacancies from the search results; returns a ScanResult.

    Raises whatever the search request raises (network error, expired login, ...).
    A single vacancy that fails to load is counted in `failed` and skipped.
    """
    session_factory = session_factory or db.Session
    search = search or {}
    query = search.get("text", DEFAULT_SEARCH["text"])
    started = time.monotonic()
    result = ScanResult(source=source)

    ids = []
    session_id = None  # from page 0; the site sends it back on every following page
    for page in range(max_pages):
        params = {**search, "search_session_id": session_id} if session_id else search
        try:
            found = hh.get_search_page(page, **params)
        except VacancyIdsNotFoundError:
            break
        ids.extend(found.ids)
        session_id = session_id or found.session_id
        result.pages += 1
    ids = list(dict.fromkeys(int(i) for i in ids))  # drop duplicates, keep order
    result.found = len(ids)

    with session_factory() as session:
        known = db.known_ids(session)
        seen_again = [i for i in ids if i in known]
        db.touch_seen(session, seen_again)
        session.commit()
        result.known = len(seen_again)

        for vacancy_id in (i for i in ids if i not in known):
            try:
                data = hh.get_vacancy(vacancy_id, query)
                if data is None:
                    raise ValueError("page has no vacancy data")
                db.upsert_vacancy(session, data, search_query=query)
                session.commit()
                result.new += 1
            except Exception:
                session.rollback()
                result.failed += 1
                log.exception("could not store vacancy %s", vacancy_id)
            sleep(delay)

        result.pending_match = len(db.pending_match(session))

    result.seconds = time.monotonic() - started
    log.info(result.summary())
    return result


def run_job():
    """The full job used by the scanner: make sure the DB exists, log in if needed, scan.

    Login codes are requested through Telegram (a scan run by cron cannot ask on stdin).
    """
    db.init_db()
    hh = HH.from_auth_dir(telegram=True)
    return scan(hh, max_pages=int(os.getenv("HH_SCAN_PAGES", DEFAULT_MAX_PAGES)))
