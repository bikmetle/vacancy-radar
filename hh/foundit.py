"""founditgulf.com (formerly Monster Gulf): job search. No login is needed.

    search API (JSON)  ->  skip the jobs already in the DB  ->  read each new job page  ->  store

The walk over the pages is `scan.scan()`, the same as for hh.ru: `Foundit` only has the two methods
it needs (`get_search_page`, `get_vacancy`). The search API gives salary, experience and places; the
description is in the schema.org JobPosting of the job page.

Jobs go into the `vacancies` table next to the hh.ru ones, under the *negative* founditgulf job id
(the two sites number their vacancies independently), so matching, sending and `review` treat them
like any other vacancy.
"""
import json
import logging
import os
from datetime import datetime, timezone

import requests
from bs4 import BeautifulSoup

from . import db
from .client import SearchPage, VacancyIdsNotFoundError
from .scan import DEFAULT_DELAY, scan

log = logging.getLogger(__name__)

SOURCE_NAME = "founditgulf"
BASE_URL = "https://www.founditgulf.com"
SEARCH_URL = f"{BASE_URL}/seeker-srp/api/searchResultsPage"
PAGE_SIZE = 20  # the API never returns more, whatever `limit` says
SORT_NEWEST = 2
TIMEOUT = 30  # seconds

DEFAULT_QUERY = "python"
DEFAULT_FRESHNESS_DAYS = 3
DEFAULT_MAX_PAGES = 10

HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:142.0) Gecko/20100101 Firefox/142.0",
    "Accept-Language": "en-US,en;q=0.9",
    "x-source-site-context": "monstergulf",  # which of the foundit sites is asked
}


def search_params(query, locations=(), experience=(), freshness_days=None):
    """Query string of the search API, without the paging part.

    `locations` are city / country names or "Remote" (any of them); `experience` are years, e.g. (3, 4).
    The API ignores the `countries` parameter the website also sends, so it is not used.
    """
    params = {"query": query, "sort": SORT_NEWEST}
    if locations:
        params["locations"] = list(locations)
    if experience:
        params["experienceRanges"] = [f"{years}~{years}" for years in experience]
    if freshness_days:
        params["jobFreshness"] = freshness_days
    return params


def _clean(values):
    """Stripped, non-empty strings without repeats, in order."""
    return list(dict.fromkeys(v.strip() for v in values if isinstance(v, str) and v.strip()))


def _from_millis(value):
    if not isinstance(value, (int, float)) or value <= 0:
        return None
    return datetime.fromtimestamp(value / 1000, timezone.utc)


def _from_iso(value):
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def parse_job_posting(html):
    """The schema.org JobPosting embedded in a job page, or None (closed job, block page, ...)."""
    for tag in BeautifulSoup(html, "html.parser").find_all("script", type="application/ld+json"):
        try:
            data = json.loads(tag.string or "", strict=False)
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("@type") == "JobPosting":
            return data
    return None


def _locations(item):
    """(places as text, whether one of them is "Remote")."""
    entries = [e for e in item.get("locations") or [] if isinstance(e, dict)]
    with_city = {e.get("country") for e in entries if e.get("city")}
    places = [
        ", ".join(_clean([e.get("city"), e.get("country")]))
        for e in entries if e.get("city") or e.get("country") not in with_city
    ]
    remote = any(str(e.get(k)).lower() == "remote" for e in entries for k in ("city", "country"))
    return "; ".join(_clean(places)), remote


def _salary(item):
    """Monthly salary from a search result; all empty when it is not given or confidential."""
    empty = {"salary_from": None, "salary_to": None, "salary_currency": None, "salary_period": None}
    if item.get("hideSalary") or item.get("jobSalaryConfidential"):
        return empty
    bounds = [item.get(k) or {} for k in ("minimumSalary", "maximumSalary")]
    low, high = (round(b.get("absoluteMonthlyValue") or 0) or None for b in bounds)
    if low is None and high is None:
        return empty
    currency = bounds[0].get("currency") or bounds[1].get("currency")
    return {"salary_from": low, "salary_to": high, "salary_currency": currency, "salary_period": "MONTH"}


def _experience(item):
    low, high = ((item.get(k) or {}).get("years") for k in ("minimumExperience", "maximumExperience"))
    if not low and not high:  # 0 - 0 means "not said"
        return None
    return f"{low or 0}-{high} years" if high else f"{low}+ years"


def _skills(item, posting):
    skills = posting.get("skills")
    if not isinstance(skills, list):
        skills = [s.get("text") for k in ("itSkills", "skills") for s in item.get(k) or []]
    return _clean(skills)


def vacancy_url(item):
    path = item.get("jdUrl") or ""
    return BASE_URL + path if path.startswith("/") else f"{BASE_URL}/job/{item['jobId']}"


def parse_vacancy(item, posting):
    """A search result plus its page's JobPosting, keyed like the `Vacancy` model columns."""
    area, remote = _locations(item)
    company = None if item.get("hideCompanyName") else (
        (posting.get("hiringOrganization") or {}).get("name") or item.get("companyName"))
    apply_url = item.get("applyUrl") or item.get("redirectUrl") or ""
    description = BeautifulSoup(posting.get("description") or "", "html.parser").get_text(separator=" ")
    return {
        "id": -int(item["jobId"]),
        "url": vacancy_url(item),
        "title": posting.get("title") or item.get("title"),
        "description": description.strip(),
        "employer_name": company,
        "area": area or None,
        **_salary(item),
        "experience": _experience(item),
        "employment_type": _clean(item.get("employmentTypes") or []) or None,
        "work_formats": ["REMOTE"] if remote or posting.get("jobLocationType") == "TELECOMMUTE" else None,
        "key_skills": _skills(item, posting),
        # many jobs are reposted from elsewhere (LinkedIn, ...) and are applied to there
        "contacts": {"apply_url": apply_url} if apply_url.startswith(("https://", "http://")) else None,
        "published_at": _from_millis(item.get("postedAt")) or _from_iso(posting.get("datePosted")),
        "expires_at": _from_iso(posting.get("validThrough")),
    }


class Foundit:
    """One search on founditgulf.com. `params` are those of `search_params`.

    Ids are the negative job ids the vacancies are stored under. `get_vacancy` only knows the jobs
    that an earlier `get_search_page` returned.
    """

    def __init__(self, params, session=None):
        self.params = params
        self.session = session or requests.Session()
        self.session.headers.update(HEADERS)
        self._items = {}

    def get_search_page(self, page=None, **_search):
        """Ids on the 0-based result page; VacancyIdsNotFoundError past the last one.

        Raises on an HTTP error or an answer that is not the expected JSON, so a broken or blocked
        search is reported instead of looking like "no new jobs".
        """
        params = {**self.params, "start": (page or 0) * PAGE_SIZE, "limit": PAGE_SIZE}
        response = self.session.get(SEARCH_URL, params=params, timeout=TIMEOUT,
                                    headers={"Accept": "application/json"})
        log.info("search page=%s status=%s", page, response.status_code)
        response.raise_for_status()
        data = response.json()["data"]
        ids = []
        for item in data:
            if str(item.get("jobId", "")).isdigit():
                self._items[-int(item["jobId"])] = item
                ids.append(-int(item["jobId"]))
        if not ids:
            raise VacancyIdsNotFoundError
        return SearchPage(ids, None)

    def get_vacancy(self, vacancy_id, query=None):
        """Fields of a job found by the search, or None if its page has no posting."""
        item = self._items[vacancy_id]
        response = self.session.get(vacancy_url(item), timeout=TIMEOUT, headers={"Accept": "text/html"})
        response.raise_for_status()
        posting = parse_job_posting(response.text)
        return parse_vacancy(item, posting) if posting else None


def _list(name):
    return [part.strip() for part in os.getenv(name, "").split(",") if part.strip()]


def run_job(session_factory=None, delay=DEFAULT_DELAY):
    """The job used by the scanner: one search as configured in .env (FG_*), new jobs stored."""
    db.init_db()
    query = os.getenv("FG_QUERY", "").strip() or DEFAULT_QUERY
    hh = Foundit(search_params(
        query,
        locations=_list("FG_LOCATIONS"),
        experience=_list("FG_EXPERIENCE"),
        freshness_days=int(os.getenv("FG_FRESHNESS_DAYS") or DEFAULT_FRESHNESS_DAYS),
    ))
    return scan(hh, session_factory, max_pages=int(os.getenv("FG_SCAN_PAGES") or DEFAULT_MAX_PAGES),
                delay=delay, search={"text": query}, source=SOURCE_NAME)
