from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.orm import sessionmaker

from hh import db


@pytest.fixture
def session():
    engine = db.make_engine("sqlite://")
    db.init_db(engine)
    with sessionmaker(engine, expire_on_commit=False)() as s:
        yield s


def scraped(vacancy_id=1, **over):
    data = {
        "id": vacancy_id,
        "url": f"https://hh.ru/vacancy/{vacancy_id}",
        "title": "Python dev",
        "description": "text",
        "employer_id": 7,
        "employer_name": "Acme",
        "published_at": datetime(2026, 12, 17, 7, 0, tzinfo=timezone(timedelta(hours=3))),
        "key_skills": ["Git"],
    }
    data.update(over)
    return data


def test_upsert_creates_row(session):
    v, created = db.upsert_vacancy(session, scraped(), search_query="python")
    assert created is True
    assert (v.id, v.title, v.search_query) == (1, "Python dev", "python")
    assert v.is_matching is None and v.sent_to_tg is False and v.applied is False
    assert v.first_seen_at is not None and v.last_seen_at is not None


def test_datetimes_are_stored_as_naive_utc(session):
    v, _ = db.upsert_vacancy(session, scraped())
    assert v.published_at == datetime(2026, 12, 17, 4, 0)
    assert v.published_at.tzinfo is None


def test_rescrape_refreshes_scraped_fields_only(session):
    db.upsert_vacancy(session, scraped(), search_query="python")
    db.set_match(session, 1, True, reason="fits", score=80, model="m")
    db.mark_sent(session, 1)
    db.mark_applied(session, 1, cover_letter="hi")
    first_seen = session.get(db.Vacancy, 1).first_seen_at

    v, created = db.upsert_vacancy(session, scraped(title="Renamed"), search_query="other")

    assert created is False
    assert v.title == "Renamed"                                  # refreshed
    assert v.search_query == "python"                            # first query kept
    assert v.first_seen_at == first_seen
    assert (v.is_matching, v.match_score, v.sent_to_tg, v.applied) == (True, 80, True, True)
    assert v.cover_letter == "hi"


def test_upsert_ignores_unknown_keys(session):
    v, _ = db.upsert_vacancy(session, scraped(not_a_column="x"))
    assert not hasattr(v, "not_a_column")


def test_set_match_records_verdict(session):
    db.upsert_vacancy(session, scraped())
    v = db.set_match(session, 1, False, reason="needs PHP", score=10, model="gpt")
    assert (v.is_matching, v.match_reason, v.match_score, v.matched_by) == (False, "needs PHP", 10, "gpt")
    assert v.matched_at is not None


def test_mark_sent_sets_flag_and_time(session):
    db.upsert_vacancy(session, scraped())
    v = db.mark_sent(session, 1)
    assert v.sent_to_tg is True and v.sent_to_tg_at is not None


@pytest.mark.parametrize("func", [
    lambda s: db.set_match(s, 99, True),
    lambda s: db.mark_sent(s, 99),
    lambda s: db.mark_applied(s, 99),
])
def test_unknown_vacancy_raises_keyerror(session, func):
    with pytest.raises(KeyError):
        func(session)


def test_pending_match_newest_first_and_excludes_evaluated(session):
    old = datetime(2026, 1, 1, tzinfo=timezone.utc)
    new = datetime(2026, 6, 1, tzinfo=timezone.utc)
    db.upsert_vacancy(session, scraped(1, published_at=old))
    db.upsert_vacancy(session, scraped(2, published_at=new))
    db.upsert_vacancy(session, scraped(3, published_at=new))
    db.set_match(session, 3, False)
    assert [v.id for v in db.pending_match(session)] == [2, 1]
    assert [v.id for v in db.pending_match(session, limit=1)] == [2]


def test_unsent_matches_only_matching_and_unsent(session):
    for i in (1, 2, 3, 4):
        db.upsert_vacancy(session, scraped(i))
    db.set_match(session, 1, True)
    db.set_match(session, 2, True)
    db.set_match(session, 3, False)          # not matching
    db.mark_sent(session, 2)                 # already sent
    assert [v.id for v in db.unsent_matches(session)] == [1]


def test_known_ids(session):
    db.upsert_vacancy(session, scraped(1))
    db.upsert_vacancy(session, scraped(2))
    assert db.known_ids(session) == {1, 2}


def test_json_columns_round_trip(session):
    db.upsert_vacancy(session, scraped(work_formats=["REMOTE"], contacts={"email": "a@b.c"}))
    session.commit()
    session.expire_all()
    v = session.get(db.Vacancy, 1)
    assert v.key_skills == ["Git"] and v.work_formats == ["REMOTE"] and v.contacts == {"email": "a@b.c"}


def test_touch_seen_updates_only_given_ids(session):
    db.upsert_vacancy(session, scraped(1))
    db.upsert_vacancy(session, scraped(2))
    for v in session.query(db.Vacancy):
        v.last_seen_at = datetime(2020, 1, 1)
    session.flush()
    db.touch_seen(session, ["1"])
    session.expire_all()
    assert session.get(db.Vacancy, 1).last_seen_at.year >= 2026
    assert session.get(db.Vacancy, 2).last_seen_at.year == 2020
    db.touch_seen(session, [])  # no-op, must not fail


def test_rejected_page_newest_first_with_cursor(session):
    for i in (1, 2, 3, 4):
        db.upsert_vacancy(session, scraped(i, published_at=datetime(2026, 12, 10 + i)))
    db.set_match(session, 1, False)
    db.set_match(session, 2, True)          # matching: not listed
    db.set_match(session, 3, False)
    db.set_match(session, 4, False)
    page, left = db.rejected_page(session, limit=2)
    assert [v.id for v in page] == [4, 3] and left == 1
    page, left = db.rejected_page(session, after=db.review_position(page[-1]), limit=2)
    assert [v.id for v in page] == [1] and left == 0


def test_rejected_page_without_publication_date_uses_first_seen(session):
    db.upsert_vacancy(session, scraped(1, published_at=None))
    db.set_match(session, 1, False)
    page, left = db.rejected_page(session)
    assert [v.id for v in page] == [1] and left == 0
    assert db.rejected_page(session, after=db.review_position(page[0]))[0] == []


class TestTelegramTables:
    def post(self, session, mid, chat=-1001, text="t", digest=None, **over):
        return db.add_tg_vacancy(session, chat, mid, text, digest or f"h{mid}", posted_at=datetime(2026, 12, 17, mid), **over)

    def test_groups_are_added_once_and_re_adding_refreshes_and_re_enables(self, session):
        g, created = db.upsert_tg_group(session, -1001, "Jobs", None)
        assert created and g.enabled and g.last_message_id is None
        g.enabled, g.last_message_id = False, 50
        g, created = db.upsert_tg_group(session, -1001, "Jobs renamed", "jobs")
        assert not created and g.enabled and g.title == "Jobs renamed" and g.last_message_id == 50

    def test_big_chat_ids_fit(self, session):
        db.upsert_tg_group(session, -1002345678901, "Big")
        session.commit()
        assert db.tg_groups(session)[0].chat_id == -1002345678901

    def test_disabling_a_group_keeps_the_row_and_its_vacancies(self, session):
        db.upsert_tg_group(session, -1001, "Jobs")
        self.post(session, 1)
        assert db.disable_tg_group(session, -1001) is True
        assert db.disable_tg_group(session, -5) is False
        assert [g.enabled for g in db.tg_groups(session)] == [False]
        assert db.tg_groups(session, enabled_only=True) == [] and session.query(db.TgVacancy).count() == 1

    def test_enabled_only(self, session):
        db.upsert_tg_group(session, -1, "a")
        db.upsert_tg_group(session, -2, "b")[0].enabled = False
        assert [g.chat_id for g in db.tg_groups(session, enabled_only=True)] == [-1]
        assert len(db.tg_groups(session)) == 2

    def test_a_message_is_stored_once(self, session):
        assert self.post(session, 1) is not None
        assert self.post(session, 1, digest="other") is None
        assert self.post(session, 1, chat=-1002) is not None   # same id in another chat is another message

    def test_text_known(self, session):
        self.post(session, 1, digest="abc")
        assert db.tg_text_known(session, "abc") and not db.tg_text_known(session, "zzz")

    def test_linked_text_is_kept(self, session):
        assert self.post(session, 1, linked_text="[https://teletype.in/@a/b]\nJob").linked_text.endswith("Job")

    def test_step_one_then_step_two_then_sent(self, session):
        for i in (1, 2, 3):
            self.post(session, i)
        assert [v.message_id for v in db.pending_tg_vacancy_check(session)] == [3, 2, 1]
        assert [v.message_id for v in db.pending_tg_vacancy_check(session, 2)] == [3, 2]
        assert db.pending_tg_match(session) == []          # nothing is a vacancy yet

        by_id = {v.message_id: v.id for v in db.pending_tg_vacancy_check(session)}
        v = db.set_tg_vacancy_check(session, by_id[2], True, "Python dev", "Acme", "a job offer", "m")
        assert (v.is_vacancy, v.title, v.employer_name, v.match_reason, v.is_matching) == (True, "Python dev", "Acme", "a job offer", None)
        db.set_tg_vacancy_check(session, by_id[1], False, reason="a question")
        assert [x.message_id for x in db.pending_tg_vacancy_check(session)] == [3]
        assert [x.message_id for x in db.pending_tg_match(session)] == [2]   # only vacancies go on to step 2

        v = db.set_tg_match(session, by_id[2], True, "fits", 90, "m2")
        assert (v.is_matching, v.match_score, v.match_reason, v.matched_by, v.title) == (True, 90, "fits", "m2", "Python dev")
        assert db.pending_tg_match(session) == []
        assert [x.id for x in db.unsent_tg_matches(session)] == [v.id]
        db.mark_tg_sent(session, v.id)
        assert db.unsent_tg_matches(session) == [] and session.get(db.TgVacancy, v.id).sent_to_tg_at

    def test_a_rejected_vacancy_is_not_sent(self, session):
        v = self.post(session, 1)
        db.set_tg_vacancy_check(session, v.id, True)
        db.set_tg_match(session, v.id, False, "wrong stack", 10, "m")
        assert db.unsent_tg_matches(session) == [] and db.pending_tg_match(session) == []

    def test_unknown_vacancy_raises(self, session):
        for call in (lambda: db.set_tg_vacancy_check(session, 99, True), lambda: db.set_tg_match(session, 99, True),
                     lambda: db.mark_tg_sent(session, 99)):
            with pytest.raises(KeyError):
                call()
