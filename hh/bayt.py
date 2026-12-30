"""bayt.com (Middle East job board): job search. No account is needed.

    search result pages (HTML)  ->  skip the jobs already in the DB  ->  read each new job (JSON)  ->  store

The walk over the pages is `scan.scan()`, the same as for hh.ru: `Bayt` only has the two methods it
needs (`get_search_page`, `get_vacancy`). The search cards give company, places, salary, experience
and date; the description comes from the request the site makes when a job is clicked.

bayt.com is behind Cloudflare, which answers a plain HTTP client with a bot check (403), so the
requests are made with curl_cffi, whose connection looks like Firefox's. No cookies or account are
used. Should the check show up anyway, it is reported as `BaytBlockedError`. The scan is off unless
`BAYT_SCAN=1`.

Jobs go into the `vacancies` table next to the hh.ru ones, under `ID_OFFSET` + the bayt job id
(bayt ids are in the same range as hh.ru ids), so matching, sending and `review` treat them like any
other vacancy.
"""
import logging
import os
import re
from datetime import datetime, timezone
from urllib.parse import quote, urljoin

from bs4 import BeautifulSoup
from curl_cffi import requests

from . import db
from .client import SearchPage, VacancyIdsNotFoundError
from .scan import DEFAULT_DELAY, scan

log = logging.getLogger(__name__)

SOURCE_NAME = "bayt"
BASE_URL = "https://www.bayt.com"
ID_OFFSET = 2_000_000_000  # above the hh.ru and Habr Career ids
TIMEOUT = 30  # seconds

DEFAULT_QUERY = "python"
# countries as they appear in the site's URLs; "international" is all of them
DEFAULT_LOCATIONS = ("uae", "saudi-arabia", "qatar", "oman", "bahrain", "kuwait")
DEFAULT_FRESHNESS_DAYS = 7
DEFAULT_MAX_PAGES = 5

# the "Date posted" filter of the site: days -> the value it sends
FRESHNESS_PARAM = "filters[jb_last_modification_date_interval][]"
FRESHNESS_VALUES = {1: 3, 7: 2, 30: 1}

# the browser curl_cffi presents itself as; it sends that browser's headers, User-Agent included
IMPERSONATE = "firefox"


class BaytBlockedError(Exception):
    """The site answered with a bot check instead of the page."""


def search_url(query, location):
    slug = re.sub(r"[^a-z0-9+#.]+", "-", query.lower()).strip("-")
    return f"{BASE_URL}/en/{location}/jobs/{quote(slug)}-jobs/"


def search_params(page=0, freshness_days=None):
    """Query string for the 0-based result `page`."""
    params = {}
    if freshness_days:
        if freshness_days not in FRESHNESS_VALUES:
            raise ValueError(f"BAYT_FRESHNESS_DAYS must be one of {sorted(FRESHNESS_VALUES)}, got {freshness_days}")
        params[FRESHNESS_PARAM] = FRESHNESS_VALUES[freshness_days]
    if page:
        params["page"] = page + 1
    return params


def _text(tag):
    """The text of a tag on one line, or None."""
    return (" ".join(tag.get_text(" ").split()) or None) if tag else None


def _salary(text):
    """`"$1,000 - $1,500"` -> monthly USD; anything else is left empty."""
    amounts = [int(a.replace(",", "")) for a in re.findall(r"\$\s*([\d,]*\d)", text or "")]
    if not amounts:
        return {"salary_from": None, "salary_to": None, "salary_currency": None, "salary_period": None}
    return {"salary_from": amounts[0], "salary_to": amounts[-1], "salary_currency": "USD", "salary_period": "MONTH"}


def parse_card(card):
    """One `li[data-js-job]` of a search page, or None if it has no job link."""
    link = card.select_one('a[data-js-aid="jobID"]')
    job_id = card.get("data-job-id", "")
    if link is None or not job_id.isdigit():
        return None
    location = card.select_one(".jb-label-location")
    places = [_text(span) for span in location.find_all("span")] if location else []
    posted = card.select_one('[data-automation-id="job-active-date"]')
    stamp = posted.get("data-automation-jobactivedate", "") if posted else ""
    return {
        "id": int(job_id),
        "url": urljoin(BASE_URL, link.get("href", "")),
        "title": _text(link),
        "employer_name": _text(card.select_one(".job-company-location-wrapper div > a")),
        "area": ", ".join(p for p in places if p) or None,
        "remote": card.select_one(".jb-label-remote") is not None,
        "salary": _text(card.select_one(".jb-label-salary")),
        "experience": _text(card.select_one(".jb-label-careerlevel")),
        "citizenship": _text(card.select_one(".jb-label-citizenship")),
        "published_at": datetime.fromtimestamp(int(stamp), timezone.utc) if stamp.isdigit() else None,
    }


def parse_search_page(html):
    """(cards, whether there is a next page).

    Raises ValueError for a page without jobs that is not a search page either, so a changed or
    broken site is reported instead of looking like "no new jobs".
    """
    soup = BeautifulSoup(html, "html.parser")
    cards = [c for c in map(parse_card, soup.select("li[data-js-job]")) if c]
    if not cards and not soup.select_one('[data-automation-id="heading1"]'):
        raise ValueError("bayt.com did not answer with a search page")
    next_page = soup.select_one("li.pagination-next:not(.u-none) a")
    return cards, bool(cards) and next_page is not None


def parse_job_view(html):
    """Title and description of the job panel, or None if it has no description."""
    soup = BeautifulSoup(html, "html.parser")
    body = soup.select_one('[data-jb-field="description"]')
    description = _text(body)
    if not description:
        return None
    return {"title": _text(soup.select_one("#jobViewJobTitle")), "description": description}


def parse_vacancy(card, view):
    """A search card plus its job panel, keyed like the `Vacancy` model columns."""
    description = view["description"]
    if card["citizenship"]:  # decides whether the job can be applied to at all
        description = f"Citizenship required: {card['citizenship']}. {description}"
    return {
        "id": ID_OFFSET + card["id"],
        "url": card["url"],
        "title": view["title"] or card["title"],
        "description": description,
        "employer_name": card["employer_name"],
        "area": card["area"],
        **_salary(card["salary"]),
        "experience": card["experience"],
        "work_formats": ["REMOTE"] if card["remote"] else None,
        "published_at": card["published_at"],
    }


class Bayt:
    """One query on bayt.com, searched in each of `locations`.

    Result page N is page N of every location that has one. Ids are the ones the vacancies are
    stored under. `get_vacancy` only knows the jobs that an earlier `get_search_page` returned.
    """

    def __init__(self, query=DEFAULT_QUERY, locations=DEFAULT_LOCATIONS, freshness_days=None, session=None):
        self.query, self.freshness_days = query, freshness_days
        self.locations = list(locations)
        self.session = session or requests.Session(impersonate=IMPERSONATE)
        self._open = list(self.locations)  # locations that have a further page
        self._cards = {}

    def _get(self, url, **kwargs):
        response = self.session.get(url, timeout=TIMEOUT, **kwargs)
        if response.headers.get("cf-mitigated") == "challenge":
            raise BaytBlockedError(f"bayt.com refused the request with a Cloudflare bot check ({response.status_code})")
        response.raise_for_status()
        return response

    def get_search_page(self, page=None, **_search):
        """Ids on the 0-based result page; VacancyIdsNotFoundError past the last one."""
        page = page or 0
        if page == 0:
            self._open = list(self.locations)
        ids = []
        for location in list(self._open):
            response = self._get(search_url(self.query, location),
                                 params=search_params(page, self.freshness_days),
                                 headers={"Accept": "text/html"})
            cards, has_next = parse_search_page(response.text)
            log.info("search location=%s page=%s found=%d", location, page, len(cards))
            if not has_next:
                self._open.remove(location)
            for card in cards:
                self._cards[ID_OFFSET + card["id"]] = card
                ids.append(ID_OFFSET + card["id"])
        if not ids:
            raise VacancyIdsNotFoundError
        return SearchPage(ids, None)

    def get_vacancy(self, vacancy_id, query=None):
        """Fields of a job found by the search, or None if it has no description."""
        card = self._cards[vacancy_id]
        response = self._get(f"{BASE_URL}/en/job/job/show/{card['id']}/",
                             headers={"Accept": "*/*", "X-Requested-With": "XMLHttpRequest"})
        view = parse_job_view(response.json()["data"]["job"])
        return parse_vacancy(card, view) if view else None


def run_job(session_factory=None, delay=DEFAULT_DELAY):
    """The job used by the scanner: one search as configured in .env (BAYT_*), new jobs stored."""
    db.init_db()
    query = os.getenv("BAYT_QUERY", "").strip() or DEFAULT_QUERY
    locations = [part.strip() for part in os.getenv("BAYT_LOCATIONS", "").split(",") if part.strip()]
    bayt = Bayt(
        query,
        locations=locations or DEFAULT_LOCATIONS,
        freshness_days=int(os.getenv("BAYT_FRESHNESS_DAYS") or DEFAULT_FRESHNESS_DAYS),
    )
    return scan(bayt, session_factory, max_pages=int(os.getenv("BAYT_SCAN_PAGES") or DEFAULT_MAX_PAGES),
                delay=delay, search={"text": query}, source=SOURCE_NAME)
