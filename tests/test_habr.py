"""hh/habr.py against made-up search results and pages, and its place in a scan run."""
import asyncio
import json

import pytest
from sqlalchemy.orm import sessionmaker

from hh import db, habr, scanner as hhscanner

ADMIN = 42
FIRST, SECOND = 1000000001, 1000000002


def item(vacancy_id=FIRST, **changes):
    return {
        "id": vacancy_id,
        "title": "Python Developer",
        "company": {"id": 77, "title": "Acme"},
        "locations": [{"title": "Москва"}, {"title": "Казань"}],
        "salary": {"from": 200000, "to": None, "currency": "rur"},
        "employment": "full_time",
        "qualification": "Senior",
        "remoteWork": True,
        "skills": [{"title": "Python"}, {"title": "PostgreSQL"}],
        "publishedDate": {"date": "2026-12-24T18:00:00+03:00"},
        **changes,
    }


def page(description="<p>Build <b>APIs</b></p>"):
    posting = {"@type": "JobPosting", "description": description, "validThrough": "2027-01-23"}
    return f'<html><script type="application/ld+json">{json.dumps(posting)}</script></html>'


@pytest.fixture
def factory():
    engine = db.make_engine("sqlite://")
    db.init_db(engine)
    return sessionmaker(engine, expire_on_commit=False)


class FakeHabr:
    def __init__(self, *pages, broken=()):
        self.pages, self.broken = list(pages), set(broken)
        self.searched, self.fetched = [], []

    def get_search_page(self, number=1):
        self.searched.append(number)
        return self.pages[number - 1], len(self.pages)

    def get_vacancy(self, found):
        self.fetched.append(found["id"])
        return habr.parse_vacancy(found, "<html></html>" if found["id"] in self.broken else page())


def run(client, factory, **kwargs):
    return habr.scan(client, factory, delay=0, sleep=lambda s: None, **kwargs)


class TestParse:
    def test_fields(self):
        data = habr.parse_vacancy(item(), page())
        assert data["id"] == FIRST
        assert data["url"] == f"https://career.habr.com/vacancies/{FIRST}"
        assert data["employer_name"] == "Acme"
        assert "employer_id" not in data
        assert data["area"] == "Москва, Казань"
        assert (data["salary_from"], data["salary_to"], data["salary_currency"]) == (200000, None, "RUR")
        assert data["employment_type"] == ["FULL_TIME"]
        assert data["work_formats"] == ["REMOTE"]
        assert data["experience"] == "qualification: Senior"
        assert data["key_skills"] == ["Python", "PostgreSQL"]
        assert data["description"].split() == ["Build", "APIs"]
        assert data["published_at"].hour == 18
        assert data["expires_at"].day == 23

    def test_everything_optional_missing(self):
        data = habr.parse_vacancy({"id": FIRST, "salary": {"from": None, "to": None, "currency": None}}, page(""))
        assert data["salary_currency"] is None
        assert data["area"] is None
        assert data["employment_type"] is None
        assert data["work_formats"] is None
        assert data["experience"] is None
        assert data["published_at"] is None

    def test_page_without_a_posting(self):
        assert habr.parse_vacancy(item(), "<html>blocked</html>") is None


class TestScan:
    def test_walks_all_pages_and_stores_new_vacancies(self, factory):
        client = FakeHabr([item(FIRST)], [item(SECOND), item(FIRST)])
        result = run(client, factory)
        assert client.searched == [1, 2]
        assert (result.pages, result.found, result.new, result.failed, result.pending_match) == (2, 2, 2, 0, 2)
        with factory() as session:
            stored = session.get(db.Vacancy, FIRST)
            assert stored.search_query == "python"
            assert stored.published_at.hour == 15  # stored as UTC
            assert stored.is_matching is None

    def test_page_limit(self, factory):
        client = FakeHabr([item(FIRST)], [item(SECOND)])
        assert run(client, factory, max_pages=1).found == 1
        assert client.searched == [1]

    def test_empty_search(self, factory):
        assert run(FakeHabr([]), factory).found == 0

    def test_known_vacancies_are_not_fetched_again(self, factory):
        run(FakeHabr([item(FIRST)]), factory)
        client = FakeHabr([item(FIRST), item(SECOND)])
        result = run(client, factory)
        assert client.fetched == [SECOND]
        assert (result.new, result.known) == (1, 1)

    def test_a_broken_page_is_skipped_and_retried_later(self, factory):
        result = run(FakeHabr([item(FIRST), item(SECOND)], broken={FIRST}), factory)
        assert (result.new, result.failed) == (1, 1)
        assert run(FakeHabr([item(FIRST)]), factory).new == 1


class FakeResponse:
    def __init__(self, data=None, text=""):
        self.data, self.text = data, text

    def raise_for_status(self):
        pass

    def json(self):
        return self.data


class FakeSession:
    def __init__(self, response):
        self.headers, self.response, self.requests = {}, response, []

    def get(self, url, **kwargs):
        self.requests.append((url, kwargs))
        return self.response


class TestClient:
    def test_search_request(self):
        session = FakeSession(FakeResponse({"list": [item()], "meta": {"totalPages": 3}}))
        found, total = habr.Habr(session).get_search_page(2)
        assert (len(found), total) == (1, 3)
        url, kwargs = session.requests[0]
        assert url == "https://career.habr.com/api/frontend/vacancies"
        assert kwargs["params"] == {**habr.DEFAULT_SEARCH, "page": 2}

    def test_vacancy_request(self):
        session = FakeSession(FakeResponse(text=page()))
        assert habr.Habr(session).get_vacancy(item())["title"] == "Python Developer"
        assert session.requests[0][0] == f"https://career.habr.com/vacancies/{FIRST}"


class RecordingBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text):
        self.sent.append(text)


class TestInAScanRun:
    def test_runs_after_hh_and_before_matching(self, async_redis, keys):
        order, bot = [], RecordingBot()
        scanner = hhscanner.Scanner(
            bot, async_redis, keys, ADMIN,
            scan_fn=lambda: order.append("hh") or "hh done",
            habr_scan_fn=lambda: order.append("habr") or "1 new",
            match_fn=lambda: order.append("match") or "",
        )
        asyncio.run(scanner.run())
        assert order == ["hh", "habr", "match"]
        assert "Habr Career: 1 new" in bot.sent

    def test_a_failure_is_reported_and_matching_still_runs(self, async_redis, keys):
        order, bot = [], RecordingBot()

        def boom():
            raise RuntimeError("blocked")

        scanner = hhscanner.Scanner(
            bot, async_redis, keys, ADMIN, scan_fn=lambda: "hh done",
            habr_scan_fn=boom, match_fn=lambda: order.append("match") or "",
        )
        asyncio.run(scanner.run())
        assert order == ["match"]
        assert "Habr Career scan failed: blocked" in bot.sent
