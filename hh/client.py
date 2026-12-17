"""HH: a small client for the parts of hh.ru the job-search tooling needs."""
import json
import logging
import re
from datetime import datetime
from typing import NamedTuple
from html import unescape

import requests
from bs4 import BeautifulSoup

from .auth import DEFAULT_AUTH_DIR, LoginError, load_auth, login_from_env

log = logging.getLogger(__name__)

BASE_URL = "https://hh.ru"
CHATIK_URL = "https://chatik.hh.ru"

# Headers from a browser capture that must not be replayed by `requests`:
# it sets these itself, and e.g. "br"/"zstd" encodings it cannot decode.
_SKIP_HEADERS = {"cookie", "host", "content-length", "accept-encoding", "connection"}

# Mirrors a search made in the browser. `search_field` is repeated in the URL, which
# `requests` does by itself when given a list. `search_period=1` is "last day" - enough
# for a scan every 12 hours, and the scan skips ids it already knows.
DEFAULT_SEARCH = {
    "items_on_page": "20",
    "ored_clusters": "true",
    "search_field": ["name", "description"],
    "work_format": "REMOTE",
    "search_period": "1",
    "text": "Python developer",
    "experience": "between3And6",
    "enable_snippets": "false",
    "hhtmFrom": "vacancy_search_list",
    "hhtmFromLabel": "chip_filter",
    "hhtmSource": "vacancy_search_list",
    "hhtmSourceLabel": "vacancy_search_list",
}


class VacancyIdsNotFoundError(Exception):
    pass


class SearchPage(NamedTuple):
    ids: list
    session_id: str | None  # `search_session_id` to send when asking for the next pages


# The id appears in the pager links (`...&search_session_id=<uuid>`) and in the embedded
# state (`&#34;search_session_id&#34;:&#34;<uuid>&#34;`).
_SEARCH_SESSION_RE = re.compile(
    r'search_session_id(?:=|(?:"|&quot;|&#34;):\s*(?:"|&quot;|&#34;))([0-9a-f-]{36})'
)


def parse_search_session_id(html):
    match = _SEARCH_SESSION_RE.search(html)
    return match.group(1) if match else None


def parse_applicable_vacancy_ids(html):
    """Ids of vacancies in a search-results page that still have an apply button."""
    soup = BeautifulSoup(html, "html.parser")
    ids = []
    seen = set()

    for card in soup.select('div[id][class*="vacancy-card"]'):
        apply_link = card.select_one(
            'a[data-qa="vacancy-serp__vacancy_response"][href*="vacancy_response"]'
        )
        if not apply_link:
            continue
        link_text = apply_link.get_text(" ", strip=True)
        if "Apply" not in link_text and "Откликнуться" not in link_text:
            continue

        vacancy_id = None
        match = re.search(r"[?&]vacancyId=(\d+)", apply_link.get("href", ""))
        if match:
            vacancy_id = match.group(1)
        elif card.get("id", "").isdigit():
            vacancy_id = card["id"]

        if vacancy_id and vacancy_id not in seen:
            seen.add(vacancy_id)
            ids.append(vacancy_id)

    return ids


def _parse_datetime(value):
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None


def _first(value):
    """JSON-LD fields may be a single object or a list of them."""
    return value[0] if isinstance(value, list) and value else value


def parse_vacancy_page(html, vacancy_id):
    """Structured fields of a vacancy page, keyed like the `Vacancy` model columns.

    Returns None when the page has no JSON-LD posting (deleted / archived vacancy,
    anti-bot page, ...). Contacts are not on the public page, so they are not included.
    """
    soup = BeautifulSoup(html, "html.parser")
    script_tag = soup.find("script", type="application/ld+json")
    if not script_tag:
        return None
    posting = json.loads(script_tag.string)

    def text(qa):
        el = soup.select_one(f'[data-qa="{qa}"]')
        return el.get_text(" ", strip=True).replace("\xa0", " ") if el else None

    salary = posting.get("baseSalary") or {}
    salary_value = salary.get("value") or {}
    if not isinstance(salary_value, dict):  # a single number: exact amount
        salary_value = {"minValue": salary_value, "maxValue": salary_value}

    if soup.select_one('[data-qa="vacancy-salary-compensation-type-gross"]'):
        salary_gross = True
    elif soup.select_one('[data-qa="vacancy-salary-compensation-type-net"]'):
        salary_gross = False
    else:
        salary_gross = None

    employer_link = soup.select_one('a[data-qa="vacancy-company-name"]')
    employer_match = re.search(r"/employer/(\d+)", employer_link.get("href", "")) if employer_link else None

    # The state JSON is embedded HTML-escaped (&#34;). Take the plain list of strings
    # (["REMOTE", ...]), not the list of {id, text} objects that shares the key name.
    work_formats = None
    formats_match = re.search(r'workFormats(?:"|&quot;|&#34;):\s*(\[[^\]{}]*\])', html)
    if formats_match:
        try:
            work_formats = json.loads(unescape(formats_match.group(1)))
        except ValueError:
            pass

    address = (_first(posting.get("jobLocation")) or {}).get("address") or {}
    employment_type = posting.get("employmentType")
    if isinstance(employment_type, str):
        employment_type = [employment_type]

    description_html = posting.get("description", "")
    return {
        "id": int(vacancy_id),
        "url": f"{BASE_URL}/vacancy/{vacancy_id}",
        "title": posting.get("title"),
        "description": BeautifulSoup(description_html, "html.parser").get_text(separator=" "),
        "employer_id": int(employer_match.group(1)) if employer_match else None,
        "employer_name": (posting.get("hiringOrganization") or {}).get("name"),
        "area": address.get("addressLocality"),
        "address": text("vacancy-view-raw-address"),
        "salary_from": salary_value.get("minValue"),
        "salary_to": salary_value.get("maxValue"),
        "salary_currency": salary.get("currency"),
        "salary_period": salary_value.get("unitText"),
        "salary_gross": salary_gross,
        "experience": text("vacancy-experience"),
        "employment_type": employment_type,
        "work_formats": work_formats,
        "key_skills": [
            el.get_text(" ", strip=True).replace("\xa0", " ")
            for el in soup.select('[data-qa="skills-element"]')
        ],
        "published_at": _parse_datetime(posting.get("datePosted")),
        "expires_at": _parse_datetime(posting.get("validThrough")),
    }


class HH:
    """Authenticated hh.ru session built from saved cookies and headers.

    `from_auth_dir()` logs in on its own when they are missing or expired
    (or run `python -m hh login` yourself).
    """

    def __init__(self, cookies, headers):
        self.cookies = {c["name"]: c["value"] for c in cookies}
        self.headers = {
            h["name"]: h["value"] for h in headers if h["name"].lower() not in _SKIP_HEADERS
        }
        self.session = requests.Session()
        self.session.headers.update(self.headers)
        self.session.cookies.update(self.cookies)

    @classmethod
    def from_auth_dir(cls, auth_dir=DEFAULT_AUTH_DIR, telegram=None):
        """Client from saved credentials; logs in (and saves them) if they are missing or expired.

        `telegram` is passed to `login_from_env` (True = always ask for the code via Telegram).
        """
        try:
            hh = cls(*load_auth(auth_dir))
        except LoginError:
            log.info("no saved credentials - logging in")
            return cls(*login_from_env(auth_dir=auth_dir, telegram=telegram))

        if not hh.is_authenticated():
            log.info("saved credentials expired - logging in")
            return cls(*login_from_env(auth_dir=auth_dir, telegram=telegram))
        return hh

    def is_authenticated(self):
        """True if the saved cookies still give a logged-in session.

        Calls the chat list endpoint the site itself uses; it answers 200 only for a
        valid session. Any other status (401/403, ...) means: run `python -m hh login`.
        """
        response = self.session.get(
            f"{CHATIK_URL}/chatik/api/chats",
            params={
                "filterUnread": "false",
                "filterHasTextMessage": "false",
                "reason": "action",
                "do_not_track_session_events": "true",
            },
            # Override the page-navigation defaults: this is a cross-origin XHR.
            headers={
                "Accept": "application/json",
                "Origin": BASE_URL,
                "Referer": f"{BASE_URL}/",
                "Sec-Fetch-Dest": "empty",
                "Sec-Fetch-Mode": "cors",
                "Sec-Fetch-Site": "same-site",
            },
            timeout=30,
        )
        log.info("auth check status=%s", response.status_code)
        return response.status_code == 200

    def get_search_page(self, page=None, **search):
        """One search-results page: applicable vacancy ids and the search session id.

        `page` is 0-based. To walk the pages like the site does, take `session_id` from
        page 0 and pass it back as `search_session_id=` for the next pages.
        `search` overrides DEFAULT_SEARCH params (e.g. text="django").
        Raises VacancyIdsNotFoundError when the page has none (usually: no more pages).
        """
        params = {**DEFAULT_SEARCH, **search}
        if page:
            params["page"] = page

        response = self.session.get(f"{BASE_URL}/search/vacancy", params=params)
        log.info("search page=%s status=%s length=%s", page, response.status_code, len(response.text))

        ids = parse_applicable_vacancy_ids(response.text)
        log.info("found %d vacancies with Откликнуться", len(ids))
        if not ids:
            raise VacancyIdsNotFoundError
        return SearchPage(ids, parse_search_session_id(response.text))

    def get_vacancy_ids(self, page=None, **search):
        """Ids of applicable vacancies on one search-results page (see `get_search_page`)."""
        return self.get_search_page(page, **search).ids

    def get_vacancy(self, vacancy_id, query=DEFAULT_SEARCH["text"]):
        """Structured vacancy fields (see `parse_vacancy_page`), or None if the page has none."""
        response = self.session.get(
            f"{BASE_URL}/vacancy/{vacancy_id}",
            params={"query": query, "hhtmFrom": "vacancy_search_list"},
            timeout=30,
        )
        log.info("vacancy %s data fetched", vacancy_id)
        return parse_vacancy_page(response.text, vacancy_id)

    def get_vacancy_description(self, vacancy_id, query=DEFAULT_SEARCH["text"]):
        """Plain-text description of a vacancy, or "" if the page has none."""
        vacancy = self.get_vacancy(vacancy_id, query)
        return vacancy["description"] if vacancy else ""
