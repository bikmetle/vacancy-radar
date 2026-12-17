import pytest
from sqlalchemy.orm import sessionmaker

from hh import VacancyIdsNotFoundError, db, scan
from hh.client import SearchPage


class FakeHH:
    """pages: list of id lists, one per search page. vacancies: id -> dict | None | Exception."""

    def __init__(self, pages, vacancies=None, search_error=None):
        self.pages, self.vacancies, self.search_error = pages, vacancies or {}, search_error
        self.search_calls, self.fetched = [], []

    def get_search_page(self, page=None, **search):
        self.search_calls.append((page, search))
        if self.search_error:
            raise self.search_error
        if page >= len(self.pages):
            raise VacancyIdsNotFoundError
        return SearchPage(list(self.pages[page]), "sess-1")

    def get_vacancy(self, vacancy_id, query=None):
        self.fetched.append(vacancy_id)
        value = self.vacancies.get(
            vacancy_id,
            {"id": vacancy_id, "url": f"https://hh.ru/vacancy/{vacancy_id}", "title": f"v{vacancy_id}"},
        )
        if isinstance(value, Exception):
            raise value
        return value


@pytest.fixture
def factory():
    engine = db.make_engine("sqlite://")
    db.init_db(engine)
    return sessionmaker(engine, expire_on_commit=False)


def run(hh, factory, **kw):
    return scan.scan(hh, factory, delay=0, sleep=lambda s: None, **kw)


def stored_ids(factory):
    with factory() as s:
        return db.known_ids(s)


def test_stores_new_vacancies(factory):
    hh = FakeHH([[1, 2], [3]])
    result = run(hh, factory)
    assert (result.pages, result.found, result.new, result.known, result.failed) == (2, 3, 3, 0, 0)
    assert result.pending_match == 3
    assert stored_ids(factory) == {1, 2, 3}
    with factory() as s:
        assert s.get(db.Vacancy, 1).search_query == scan.DEFAULT_SEARCH["text"]


def test_known_vacancies_are_not_fetched_again_but_marked_seen(factory):
    run(FakeHH([[1, 2]]), factory)
    hh = FakeHH([[2, 3]])
    result = run(hh, factory)
    assert hh.fetched == [3]
    assert (result.new, result.known) == (1, 1)
    assert stored_ids(factory) == {1, 2, 3}


def test_keeps_match_state_of_known_vacancies(factory):
    run(FakeHH([[1]]), factory)
    with factory() as s:
        db.set_match(s, 1, True, score=90)
        s.commit()
    result = run(FakeHH([[1]]), factory)
    assert result.pending_match == 0
    with factory() as s:
        assert s.get(db.Vacancy, 1).is_matching is True


def test_duplicate_ids_across_pages_fetched_once(factory):
    hh = FakeHH([[1, 2], [2, 3]])
    result = run(hh, factory)
    assert hh.fetched == [1, 2, 3] and result.found == 3


def test_failures_are_counted_and_do_not_stop_the_scan(factory):
    hh = FakeHH([[1, 2, 3]], {1: RuntimeError("boom"), 2: None})
    result = run(hh, factory)
    assert (result.new, result.failed) == (1, 2)
    assert stored_ids(factory) == {3}


def test_respects_max_pages(factory):
    hh = FakeHH([[1], [2], [3], [4]])
    result = run(hh, factory, max_pages=2)
    assert result.pages == 2 and [c[0] for c in hh.search_calls] == [0, 1]


def test_search_session_id_from_first_page_is_sent_on_next_pages(factory):
    hh = FakeHH([[1], [2], [3]])
    run(hh, factory)
    assert [c[1].get("search_session_id") for c in hh.search_calls[:3]] == [None, "sess-1", "sess-1"]


def test_search_params_are_forwarded(factory):
    hh = FakeHH([[1]])
    run(hh, factory, search={"text": "django"})
    assert hh.search_calls[0] == (0, {"text": "django"})
    with factory() as s:
        assert s.get(db.Vacancy, 1).search_query == "django"


def test_empty_search_is_not_an_error(factory):
    result = run(FakeHH([]), factory)
    assert (result.pages, result.found, result.new) == (0, 0, 0)


def test_search_errors_propagate(factory):
    with pytest.raises(ConnectionError):
        run(FakeHH([[1]], search_error=ConnectionError("down")), factory)


def test_pauses_between_vacancy_requests(factory):
    sleeps = []
    scan.scan(FakeHH([[1, 2]]), factory, delay=0.7, sleep=sleeps.append)
    assert sleeps == [0.7, 0.7]


def test_summary_text():
    text = scan.ScanResult(pages=3, found=20, new=5, known=14, failed=1, pending_match=5, seconds=12.4).summary()
    assert "12s" in text and "3 pages" in text and "5 new" in text and "14 already known" in text
    assert "1 failed" in text and "5 waiting for CV match" in text


def test_run_job_uses_telegram_login(monkeypatch):
    seen = {}
    monkeypatch.setattr(scan.db, "init_db", lambda: seen.setdefault("init", True))
    monkeypatch.setattr(scan.HH, "from_auth_dir", classmethod(lambda cls, **kw: seen.update(kw) or "hh"))
    monkeypatch.setattr(scan, "scan", lambda hh, max_pages: (seen.update(hh=hh, pages=max_pages), "result")[1])
    monkeypatch.setenv("HH_SCAN_PAGES", "4")
    assert scan.run_job() == "result"
    assert seen == {"init": True, "telegram": True, "hh": "hh", "pages": 4}
