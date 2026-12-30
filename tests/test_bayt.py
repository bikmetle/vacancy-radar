import pytest
from curl_cffi import requests
from sqlalchemy.orm import sessionmaker

from hh import bayt, db


def card(job_id=5515577, extra=""):
    return f"""
    <li data-js-job data-job-id="{job_id}">
      <h2><a data-js-aid="jobID" href="/en/saudi-arabia/jobs/python-developer-{job_id}/">Python Developer</a></h2>
      <div class="job-company-location-wrapper"><div><a class="t-default">Acme</a></div></div>
      <div class="jb-descr">Summary: short</div>
      <dl>
        <dt class="jb-label-location job-company-location-wrapper"><a><span>Jeddah</span></a>, <a><span>Saudi Arabia</span></a></dt>
        {extra}
      </dl>
      <span data-automation-id="job-active-date" data-automation-jobActiveDate="1796204078">27 days ago</span>
    </li>"""


EXTRA = """
<dt class="jb-label-remote">Remote</dt>
<dt class="jb-label-careerlevel">Mid career<span> · </span>5-10 Years of Experience</dt>
<dt class="jb-label-citizenship">Saudi nationals</dt>
<dt class="jb-label-salary">$1,000 - $1,500</dt>
"""


def search_html(*cards, has_next=False):
    hidden = "" if has_next else " u-none"
    return (f'<h1 data-automation-id="heading1">Python Jobs</h1><ul>{"".join(cards)}'
            f'<li class="pagination-next{hidden}"><a href="?page=2"></a></li></ul>')


VIEW = """
<h2 id="jobViewJobTitle"><a> Software Engineer (AI) </a></h2>
<div data-jb-field="description"><p>Build <b>things</b></p></div>
"""


class Response:
    def __init__(self, text="", data=None, status_code=200, headers=None):
        self.text, self.data, self.status_code, self.headers = text, data, status_code, headers or {}

    def json(self):
        return self.data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(f"status {self.status_code}")


class FakeSite:
    """pages: {location: [search html, ...]}. Every job panel answers `view`."""

    def __init__(self, pages, view=VIEW):
        self.pages, self.view = pages, view
        self.searches, self.fetched = [], []

    def get(self, url, params=None, **kwargs):
        if "/job/job/show/" in url:
            self.fetched.append(url)
            return Response(data={"data": {"job": self.view}})
        location = url.split("/")[4]
        page = (params or {}).get("page", 1)
        self.searches.append((location, page))
        return Response(self.pages[location][page - 1])


@pytest.fixture
def factory():
    engine = db.make_engine("sqlite://")
    db.init_db(engine)
    return sessionmaker(engine, expire_on_commit=False)


def test_parse_vacancy():
    (found,), has_next = bayt.parse_search_page(search_html(card(extra=EXTRA)))
    v = bayt.parse_vacancy(found, bayt.parse_job_view(VIEW))
    assert not has_next
    assert v["id"] == bayt.ID_OFFSET + 5515577
    assert v["url"] == "https://www.bayt.com/en/saudi-arabia/jobs/python-developer-5515577/"
    assert (v["title"], v["employer_name"], v["area"]) == ("Software Engineer (AI)", "Acme", "Jeddah, Saudi Arabia")
    assert v["description"] == "Citizenship required: Saudi nationals. Build things"
    assert (v["salary_from"], v["salary_to"], v["salary_currency"], v["salary_period"]) == (1000, 1500, "USD", "MONTH")
    assert v["experience"] == "Mid career · 5-10 Years of Experience"
    assert v["work_formats"] == ["REMOTE"]
    assert db.to_utc_naive(v["published_at"]).year == 2026


def test_card_without_optional_fields():
    (found,), _ = bayt.parse_search_page(search_html(card()))
    v = bayt.parse_vacancy(found, {"title": None, "description": "text"})
    assert v["title"] == "Python Developer" and v["description"] == "text"
    assert v["salary_from"] is None and v["experience"] is None and v["work_formats"] is None


def test_unexpected_pages_are_not_taken_for_no_jobs():
    assert bayt.parse_search_page(search_html()) == ([], False)
    with pytest.raises(ValueError):
        bayt.parse_search_page("<html>something else</html>")
    assert bayt.parse_job_view("<div>gone</div>") is None


def test_search_url_and_params():
    assert bayt.search_url("Python developer", "uae") == "https://www.bayt.com/en/uae/jobs/python-developer-jobs/"
    assert bayt.search_params() == {}
    assert bayt.search_params(1, 1) == {"filters[jb_last_modification_date_interval][]": 3, "page": 2}
    with pytest.raises(ValueError):
        bayt.search_params(0, 3)


def test_bot_check_is_reported(factory):
    class Blocked(FakeSite):
        def get(self, url, **kwargs):
            return Response(status_code=403, headers={"cf-mitigated": "challenge"})

    with pytest.raises(bayt.BaytBlockedError):
        bayt.scan(bayt.Bayt(session=Blocked({})), factory, delay=0)


def test_run_job_walks_every_location_and_stores_new_jobs_once(factory, monkeypatch):
    site = FakeSite({
        "uae": [search_html(card(1), has_next=True), search_html(card(2))],
        "qatar": [search_html(card(1), card(3))],
    })
    monkeypatch.setattr(bayt.db, "init_db", lambda: None)
    monkeypatch.setattr(bayt.requests, "Session", lambda **kwargs: site)
    monkeypatch.setenv("BAYT_LOCATIONS", "uae, qatar")

    result = bayt.run_job(factory, delay=0)
    assert (result.pages, result.found, result.new, result.failed) == (2, 3, 3, 0)
    assert result.summary().startswith("bayt scan finished")
    assert site.searches == [("uae", 1), ("qatar", 1), ("uae", 2)]
    with factory() as session:
        assert db.known_ids(session) == {bayt.ID_OFFSET + i for i in (1, 2, 3)}

    again = bayt.run_job(factory, delay=0)
    assert (again.new, again.known) == (0, 3) and len(site.fetched) == 3
