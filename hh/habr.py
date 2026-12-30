"""One scan of Habr Career (career.habr.com): store the vacancies we have not seen before.

    search API pages  ->  skip the ones already in the DB  ->  fetch the new ones' pages + upsert

Both are public, so no login is needed. The search API gives the structured fields; the
description is only on the vacancy page (its JSON-LD posting).

The rows go into the same `vacancies` table as hh.ru ones, so matching against the CV, sending
and `review` treat them alike. Habr ids start at 1 000 000 000, far above hh.ru ids.
`employer_id` is left empty: Habr company ids are unrelated to hh.ru employer ids, which key
the company contacts cache.
"""
import json
import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime

import requests
from bs4 import BeautifulSoup

from . import db
from .scan import DEFAULT_DELAY, DEFAULT_MAX_PAGES, ScanResult

log = logging.getLogger(__name__)

BASE_URL = "https://career.habr.com"
SEARCH_URL = f"{BASE_URL}/api/frontend/vacancies"
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64; rv:140.0) Gecko/20100101 Firefox/140.0"
TIMEOUT = 30  # seconds per request

# Mirrors a search made in the browser: remote backend vacancies mentioning python.
# Newest first, so the page limit only ever cuts off the oldest ones.
DEFAULT_SEARCH = {
    "q": "python",
    "remote": "1",
    "s[]": "2",  # specialization: backend developer
    "type": "all",
    "sort": "date",
}


@dataclass
class HabrScanResult(ScanResult):
    def summary(self):
        return (
            f"scan finished in {self.seconds:.0f}s: {self.pages} pages, "
            f"{self.found} vacancies found, {self.new} new, {self.known} already known, "
            f"{self.failed} failed. {self.pending_match} waiting for CV match."
        )


def _parse_datetime(value):
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None


def parse_vacancy(item, html):
    """One search result plus its vacancy page, keyed like the `Vacancy` model columns.

    Returns None when the page has no JSON-LD posting (closed vacancy, anti-bot page, ...).
    """
    script_tag = BeautifulSoup(html, "html.parser").find("script", type="application/ld+json")
    if not script_tag:
        return None
    posting = json.loads(script_tag.string)

    salary = item.get("salary") or {}
    has_salary = salary.get("from") is not None or salary.get("to") is not None
    currency = (salary.get("currency") or "").upper() if has_salary else ""
    employment = item.get("employment")
    qualification = item.get("qualification")

    return {
        "id": int(item["id"]),
        "url": f"{BASE_URL}/vacancies/{item['id']}",
        "title": item.get("title"),
        "description": BeautifulSoup(posting.get("description") or "", "html.parser").get_text(separator=" "),
        "employer_name": (item.get("company") or {}).get("title"),
        "area": ", ".join(x["title"] for x in item.get("locations") or []) or None,
        "salary_from": salary.get("from"),
        "salary_to": salary.get("to"),
        "salary_currency": currency or None,
        "experience": f"qualification: {qualification}" if qualification else None,
        "employment_type": [employment.upper()] if employment else None,
        "work_formats": ["REMOTE"] if item.get("remoteWork") else None,
        "key_skills": [x["title"] for x in item.get("skills") or []],
        "published_at": _parse_datetime((item.get("publishedDate") or {}).get("date")),
        "expires_at": _parse_datetime(posting.get("validThrough")),
    }


class Habr:
    """Anonymous client for the Habr Career search API and vacancy pages."""

    def __init__(self, session=None):
        self.session = session or requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT, "Accept-Language": "ru,en;q=0.8"})

    def get_search_page(self, page=1):
        """(search results, total number of pages) for the 1-based `page`."""
        response = self.session.get(SEARCH_URL, params={**DEFAULT_SEARCH, "page": page},
                                    headers={"Accept": "application/json"}, timeout=TIMEOUT)
        response.raise_for_status()
        data = response.json()
        log.info("habr search page=%s found=%d", page, len(data["list"]))
        return data["list"], data["meta"]["totalPages"]

    def get_vacancy(self, item):
        """Structured fields of one search result (see `parse_vacancy`), or None."""
        response = self.session.get(f"{BASE_URL}/vacancies/{item['id']}", timeout=TIMEOUT)
        response.raise_for_status()
        log.info("habr vacancy %s data fetched", item["id"])
        return parse_vacancy(item, response.text)


def scan(habr, session_factory=None, max_pages=DEFAULT_MAX_PAGES, delay=DEFAULT_DELAY, sleep=time.sleep):
    """Store new vacancies from the search results; returns a HabrScanResult.

    Raises whatever the search request raises (network error, anti-bot block, ...).
    A single vacancy that fails to load is counted in `failed` and tried again next time.
    """
    session_factory = session_factory or db.Session
    started = time.monotonic()
    result = HabrScanResult()

    items = {}  # id -> search result; a vacancy can show up on two pages
    for page in range(1, max_pages + 1):
        found, total_pages = habr.get_search_page(page)
        result.pages += 1
        for item in found:
            items.setdefault(int(item["id"]), item)
        if not found or page >= total_pages:
            break
    result.found = len(items)

    with session_factory() as session:
        known = db.known_ids(session)
        seen_again = [i for i in items if i in known]
        db.touch_seen(session, seen_again)
        session.commit()
        result.known = len(seen_again)

        for vacancy_id in (i for i in items if i not in known):
            try:
                data = habr.get_vacancy(items[vacancy_id])
                if data is None:
                    raise ValueError("page has no vacancy data")
                db.upsert_vacancy(session, data, search_query=DEFAULT_SEARCH["q"])
                session.commit()
                result.new += 1
            except Exception:
                session.rollback()
                result.failed += 1
                log.exception("could not store habr vacancy %s", vacancy_id)
            sleep(delay)

        result.pending_match = len(db.pending_match(session))

    result.seconds = time.monotonic() - started
    log.info("habr %s", result.summary())
    return result


def run_job():
    """The full job used by the scanner: make sure the DB exists, scan."""
    db.init_db()
    return scan(Habr(), max_pages=int(os.getenv("HABR_SCAN_PAGES") or DEFAULT_MAX_PAGES))
