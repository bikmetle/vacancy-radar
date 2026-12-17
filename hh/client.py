"""HH: a small client for the parts of hh.ru the job-search tooling needs."""
import json
import logging
import re

import requests
from bs4 import BeautifulSoup

from .auth import DEFAULT_AUTH_DIR, LoginError, load_auth, login

log = logging.getLogger(__name__)

BASE_URL = "https://hh.ru"
CHATIK_URL = "https://chatik.hh.ru"

# Headers from a browser capture that must not be replayed by `requests`:
# it sets these itself, and e.g. "br"/"zstd" encodings it cannot decode.
_SKIP_HEADERS = {"cookie", "host", "content-length", "accept-encoding", "connection"}

DEFAULT_SEARCH = {
    "enable_snippets": "false",
    "L_save_area": "true",
    "experience": "between3And6",
    "search_field": "name",
    "work_format": "REMOTE",
    "text": "python developer",
}


class VacancyIdsNotFoundError(Exception):
    pass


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
    def from_auth_dir(cls, auth_dir=DEFAULT_AUTH_DIR):
        """Client from saved credentials; logs in (and saves them) if they are missing or expired."""
        try:
            hh = cls(*load_auth(auth_dir))
        except LoginError:
            log.info("no saved credentials - logging in")
            return cls(*login(auth_dir=auth_dir))

        if not hh.is_authenticated():
            log.info("saved credentials expired - logging in")
            return cls(*login(auth_dir=auth_dir))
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

    def get_vacancy_ids(self, page=None, **search):
        """Ids of applicable vacancies on one search-results page.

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
        return ids

    def get_vacancy_description(self, vacancy_id, query=DEFAULT_SEARCH["text"]):
        """Plain-text description of a vacancy, or "" if the page has none."""
        response = self.session.get(
            f"{BASE_URL}/vacancy/{vacancy_id}",
            params={"query": query, "hhtmFrom": "vacancy_search_list"},
        )
        log.info("vacancy %s data fetched", vacancy_id)

        script_tag = BeautifulSoup(response.text, "html.parser").find(
            "script", type="application/ld+json"
        )
        if not script_tag:
            return ""

        description_html = json.loads(script_tag.string).get("description", "")
        return BeautifulSoup(description_html, "html.parser").get_text(separator=" ")
