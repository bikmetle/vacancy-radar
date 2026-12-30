import json

import pytest
import requests
from sqlalchemy.orm import sessionmaker

from hh import VacancyIdsNotFoundError, db, foundit, messages

POSTING = {
    "@type": "JobPosting",
    "title": "AI Engineer",
    "description": "<p><strong>Build</strong> things</p>",
    "hiringOrganization": {"name": "Acme"},
    "datePosted": "2026-12-24T21:49:57+04:00",
    "validThrough": "2027-02-06T22:30:00+04:00",
    "skills": ["Python", "Docker ", "Python"],
}


def item(job_id=70444659, **extra):
    return {
        "jobId": job_id,
        "title": "AI Engineer (search)",
        "companyName": "Acme",
        "jdUrl": f"/job/ai-engineer-{job_id}",
        "applyUrl": "https://www.linkedin.com/jobs/view/1/",
        "postedAt": 1798492131000,
        "locations": [{"country": "United Arab Emirates"}, {"city": "Dubai", "country": "United Arab Emirates"}],
        "minimumExperience": {"years": 3},
        "maximumExperience": {"years": 5},
        "minimumSalary": {"currency": "AED", "absoluteValue": 180000, "absoluteMonthlyValue": 15000},
        "maximumSalary": {"currency": "AED", "absoluteValue": 300000, "absoluteMonthlyValue": 25000},
        "employmentTypes": ["Full time"],
        **extra,
    }


def page_html(posting=POSTING):
    scripts = [{"@type": "BreadcrumbList"}] + ([posting] if posting else [])
    return "".join(f'<script type="application/ld+json">{json.dumps(s)}</script>' for s in scripts)


class Response:
    def __init__(self, data=None, text="", status_code=200):
        self.data, self.text, self.status_code = data, text, status_code

    def json(self):
        return self.data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"status {self.status_code}")


class FakeSite:
    """pages: list of search-result item lists. Job pages all answer `job`."""

    def __init__(self, pages, job=None, search_status=200):
        self.pages, self.job, self.search_status = pages, job or Response(text=page_html()), search_status
        self.headers, self.searches, self.fetched = {}, [], []

    def get(self, url, params=None, **kwargs):
        if url == foundit.SEARCH_URL:
            self.searches.append(params)
            page = params["start"] // foundit.PAGE_SIZE
            data = self.pages[page] if page < len(self.pages) else []
            return Response({"data": data}, status_code=self.search_status)
        self.fetched.append(url)
        return self.job


@pytest.fixture
def factory():
    engine = db.make_engine("sqlite://")
    db.init_db(engine)
    return sessionmaker(engine, expire_on_commit=False)


def test_parse_vacancy():
    v = foundit.parse_vacancy(item(), POSTING)
    assert v["id"] == -70444659
    assert v["url"] == "https://www.founditgulf.com/job/ai-engineer-70444659"
    assert (v["title"], v["employer_name"], v["description"]) == ("AI Engineer", "Acme", "Build  things")
    assert v["area"] == "Dubai, United Arab Emirates"
    assert (v["salary_from"], v["salary_to"], v["salary_currency"], v["salary_period"]) == (15000, 25000, "AED", "MONTH")
    assert v["experience"] == "3-5 years"
    assert v["key_skills"] == ["Python", "Docker"]
    assert v["work_formats"] is None
    assert v["contacts"] == {"apply_url": "https://www.linkedin.com/jobs/view/1/"}
    assert db.to_utc_naive(v["expires_at"]).hour == 18


@pytest.mark.parametrize("flag", ["hideSalary", "jobSalaryConfidential"])
def test_confidential_salary_is_not_stored(flag):
    assert foundit.parse_vacancy(item(**{flag: 1}), POSTING)["salary_from"] is None


def test_unspecified_fields_and_remote():
    zero = {"currency": "AED", "absoluteValue": 0, "absoluteMonthlyValue": 0}
    v = foundit.parse_vacancy(item(
        minimumSalary=zero, maximumSalary=zero, minimumExperience={"years": 0}, maximumExperience={"years": 0},
        locations=[{"city": "Remote", "country": "India"}], hideCompanyName=1, applyUrl="javascript:x",
    ), POSTING)
    assert v["salary_from"] is None and v["salary_currency"] is None
    assert v["experience"] is None and v["employer_name"] is None and v["contacts"] is None
    assert v["work_formats"] == ["REMOTE"]


def test_page_without_job_posting():
    assert foundit.parse_job_posting(page_html(None)) is None
    assert foundit.parse_job_posting("<html>blocked</html>") is None


def test_search_params():
    assert foundit.search_params("python") == {"query": "python", "sort": 2}
    assert foundit.search_params("go", ["Dubai", "Remote"], ["3", "4"], 1) == {
        "query": "go", "sort": 2, "locations": ["Dubai", "Remote"],
        "experienceRanges": ["3~3", "4~4"], "jobFreshness": 1,
    }


def test_search_page_past_the_end_and_blocked_search():
    with pytest.raises(VacancyIdsNotFoundError):
        foundit.Foundit({"query": "python"}, FakeSite([])).get_search_page(0)
    with pytest.raises(requests.HTTPError):
        foundit.Foundit({"query": "python"}, FakeSite([], search_status=403)).get_search_page(0)


def test_run_job_stores_new_jobs_once(factory, monkeypatch):
    site = FakeSite([[item(1), item(2)], [item(3)]])
    monkeypatch.setattr(foundit.db, "init_db", lambda: None)
    monkeypatch.setattr(foundit.requests, "Session", lambda: site)
    monkeypatch.setenv("FG_LOCATIONS", "Dubai, Remote")

    result = foundit.run_job(factory, delay=0)
    assert (result.pages, result.found, result.new, result.failed) == (2, 3, 3, 0)
    assert result.summary().startswith("founditgulf scan finished")
    assert site.searches[0]["locations"] == ["Dubai", "Remote"]
    assert (site.searches[0]["query"], site.searches[0]["jobFreshness"]) == ("python", 3)
    with factory() as session:
        assert db.known_ids(session) == {-1, -2, -3}
        assert session.get(db.Vacancy, -1).search_query == "python"

    again = foundit.run_job(factory, delay=0)
    assert (again.new, again.known) == (0, 3) and len(site.fetched) == 3


def test_failed_job_page_is_counted_and_retried_later(factory, monkeypatch):
    monkeypatch.setattr(foundit.db, "init_db", lambda: None)
    monkeypatch.setattr(foundit.requests, "Session", lambda: FakeSite([[item(1)]], job=Response(status_code=500)))
    result = foundit.run_job(factory, delay=0)
    assert (result.new, result.failed) == (0, 1)
    with factory() as session:
        assert db.known_ids(session) == set()


def test_match_message_has_the_apply_link(factory):
    with factory() as session:
        vacancy, _ = db.upsert_vacancy(session, foundit.parse_vacancy(item(), POSTING))
    text = messages.format_match(vacancy)
    assert "Apply: https://www.linkedin.com/jobs/view/1/" in text
    assert "15 000 - 25 000 AED" in text
    assert text.endswith(vacancy.url)
