"""Sending matches and `review` pages to the admin, and the message texts."""
import asyncio
import datetime

from hh import contacts as hhcontacts
from hh import db, delivery, messages

ADMIN = 4242


def run(coro):
    return asyncio.run(coro)


class FakeBot:
    def __init__(self, fail_first=False):
        self.sent, self.fail_first, self.next_id = [], fail_first, 500

    async def send_message(self, chat_id, text):
        assert chat_id == ADMIN
        if self.fail_first:
            self.fail_first = False
            raise RuntimeError("telegram down")
        self.next_id += 1
        self.sent.append((self.next_id, text))
        return type("Sent", (), {"message_id": self.next_id})()


# --- CV matches: formatting, sending, and the scan -> match -> send run ---------------

def _match_factory():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    # One shared in-memory connection: send_matches reads the DB from a worker thread.
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    db.init_db(engine)
    return sessionmaker(engine, expire_on_commit=False)


def _add_match(factory, vacancy_id, matching=True, sent=False, **over):
    data = {"id": vacancy_id, "url": f"https://hh.ru/vacancy/{vacancy_id}", "title": f"Job {vacancy_id}",
            "employer_name": "Acme", "area": "Moscow", "work_formats": ["REMOTE"],
            "salary_from": 200000, "salary_to": 300000, "salary_currency": "RUR",
            "published_at": datetime.datetime(2026, 12, 17, 4, 0)}
    with factory() as s:
        db.upsert_vacancy(s, {**data, **over}, search_query="q")
        db.set_match(s, vacancy_id, matching, reason="Python and remote fit", score=88, model="m")
        if sent:
            db.mark_sent(s, vacancy_id)
        s.commit()


class TestFormatMatch:
    def test_has_title_company_salary_reason_and_link(self):
        factory = _match_factory()
        _add_match(factory, 7)
        with factory() as s:
            text = messages.format_match(s.get(db.Vacancy, 7))
        assert text.splitlines()[0] == "Job 7"
        for part in ("Acme · Moscow", "200 000 - 300 000 RUR", "remote", "published 2026-12-17",
                     "88/100: Python and remote fit", "https://hh.ru/vacancy/7"):
            assert part in text
        assert text.endswith("https://hh.ru/vacancy/7")

    def test_missing_fields_leave_no_gaps(self):
        factory = _match_factory()
        _add_match(factory, 7, employer_name=None, area=None, work_formats=None, salary_from=None,
                   salary_to=None, published_at=None)
        with factory() as s:
            text = messages.format_match(s.get(db.Vacancy, 7))
        assert "None" not in text and "\n\n\n" not in text
        assert "salary not specified" in text

    def test_letter_that_does_not_fit_is_dropped_whole(self):
        factory = _match_factory()
        _add_match(factory, 7)
        with factory() as s:
            v = s.get(db.Vacancy, 7)
            assert "Cover letter" in messages.format_match(v, letter=("ру", "en"))
            text = messages.format_match(v, letter=("ру", "x" * messages.TELEGRAM_TEXT_LIMIT))
        assert "Cover letter" not in text and text.endswith(v.url)

    def test_is_cut_to_the_telegram_limit(self):
        factory = _match_factory()
        _add_match(factory, 7, title="T" * 5000)
        with factory() as s:
            assert len(messages.format_match(s.get(db.Vacancy, 7))) <= messages.TELEGRAM_TEXT_LIMIT


class TestSendMatches:
    def test_sends_unsent_matches_and_marks_them(self):
        factory = _match_factory()
        _add_match(factory, 1)
        _add_match(factory, 2)
        bot = FakeBot()
        assert run(delivery.send_matches(bot, ADMIN, factory, pause=0)) == 2
        assert sorted(t.splitlines()[0] for _, t in bot.sent) == ["Job 1", "Job 2"]
        with factory() as s:
            assert all(v.sent_to_tg and v.sent_to_tg_at for v in s.query(db.Vacancy))

    def test_not_matching_and_already_sent_are_skipped(self):
        factory = _match_factory()
        _add_match(factory, 1, matching=False)
        _add_match(factory, 2, sent=True)
        bot = FakeBot()
        assert run(delivery.send_matches(bot, ADMIN, factory, pause=0)) == 0
        assert bot.sent == []

    def test_not_judged_yet_is_skipped(self):
        factory = _match_factory()
        with factory() as s:
            db.upsert_vacancy(s, {"id": 1, "url": "u", "title": "x"})
            s.commit()
        bot = FakeBot()
        assert run(delivery.send_matches(bot, ADMIN, factory, pause=0)) == 0

    def test_failed_send_leaves_it_unsent_for_next_time(self):
        factory = _match_factory()
        _add_match(factory, 1)
        _add_match(factory, 2)
        bot = FakeBot(fail_first=True)
        assert run(delivery.send_matches(bot, ADMIN, factory, pause=0)) == 0
        with factory() as s:
            assert not any(v.sent_to_tg for v in s.query(db.Vacancy))
        assert run(delivery.send_matches(bot, ADMIN, factory, pause=0)) == 2  # the retry delivers both

    def test_a_vacancy_is_never_sent_twice(self):
        factory = _match_factory()
        _add_match(factory, 1)
        bot = FakeBot()
        run(delivery.send_matches(bot, ADMIN, factory, pause=0))
        run(delivery.send_matches(bot, ADMIN, factory, pause=0))
        assert len(bot.sent) == 1

    def test_message_carries_the_company_contacts(self, monkeypatch):
        from hh import contacts

        monkeypatch.setattr(hhcontacts, "contacts_for_vacancy",
                            lambda factory, vid: contacts.Contacts(website="https://acme.example/", emails=["hr@acme.example"]))
        factory = _match_factory()
        _add_match(factory, 1)
        bot = FakeBot()
        run(delivery.send_matches(bot, ADMIN, factory, pause=0))
        assert "Company contacts:\nsite: https://acme.example/\nemail: hr@acme.example" in bot.sent[0][1]

    def test_a_failed_contact_search_does_not_block_the_vacancy(self, monkeypatch):
        def boom(factory, vid):
            raise RuntimeError("search is down")

        monkeypatch.setattr(hhcontacts, "contacts_for_vacancy", boom)
        factory = _match_factory()
        _add_match(factory, 1)
        bot = FakeBot()
        assert run(delivery.send_matches(bot, ADMIN, factory, pause=0)) == 1
        assert "Company contacts" not in bot.sent[0][1]

    def test_message_carries_the_cover_letter_in_both_languages(self):
        factory = _match_factory()
        _add_match(factory, 1)
        bot = FakeBot()
        seen = []

        def letter_fn(vacancy):
            seen.append(vacancy.id)
            return "Здравствуйте!", "Hello!"

        run(delivery.send_matches(bot, ADMIN, factory, pause=0, letter_fn=letter_fn))
        text = bot.sent[0][1]
        assert seen == [1]
        assert text.endswith("Сопроводительное письмо (RU):\nЗдравствуйте!\n\nCover letter (EN):\nHello!")
        assert text.index("https://hh.ru/vacancy/1") < text.index("Сопроводительное")

    def test_a_failed_cover_letter_does_not_block_the_vacancy(self):
        def boom(vacancy):
            raise RuntimeError("model is down")

        factory = _match_factory()
        _add_match(factory, 1)
        bot = FakeBot()
        assert run(delivery.send_matches(bot, ADMIN, factory, pause=0, letter_fn=boom)) == 1
        assert "Cover letter" not in bot.sent[0][1]

    def test_no_cover_letter_without_letter_fn(self):
        factory = _match_factory()
        _add_match(factory, 1)
        bot = FakeBot()
        run(delivery.send_matches(bot, ADMIN, factory, pause=0))
        assert "Cover letter" not in bot.sent[0][1]

    def test_limit_per_run(self):
        factory = _match_factory()
        for i in (1, 2, 3):
            _add_match(factory, i)
        bot = FakeBot()
        assert run(delivery.send_matches(bot, ADMIN, factory, limit=2, pause=0)) == 2
        assert run(delivery.send_matches(bot, ADMIN, factory, limit=2, pause=0)) == 1


# --- review: not-matching vacancies, newest to oldest ------------------------------

def _rejected_factory():
    """Vacancies 1..4 published on consecutive days (4 newest); 2 matches, 5 is not judged yet."""
    factory = _match_factory()
    for i in (1, 2, 3, 4):
        _add_match(factory, i, matching=(i == 2), published_at=datetime.datetime(2026, 12, 10 + i, 4, 0))
    with factory() as s:
        db.upsert_vacancy(s, {"id": 5, "url": "https://hh.ru/vacancy/5", "published_at": datetime.datetime(2026, 12, 20)})
        s.commit()
    return factory


class TestFormatRejected:
    def test_shows_verdict_reason_and_link(self):
        factory = _match_factory()
        _add_match(factory, 7, matching=False)
        with factory() as s:
            text = messages.format_rejected(s.get(db.Vacancy, 7))
        assert text.splitlines()[0] == "Job 7"
        assert "not matching, 88/100: Python and remote fit" in text
        assert text.endswith("https://hh.ru/vacancy/7")


class TestReview:
    def go(self, factory, bot=None, **kw):
        bot = bot or FakeBot()
        status = run(delivery.review_rejected(bot, ADMIN, factory, pause=0, **kw))
        return bot, status

    def test_pages_from_newest_to_oldest_without_repeats(self):
        factory = _rejected_factory()
        bot, status = self.go(factory, size=2)
        assert [t.splitlines()[0] for _, t in bot.sent] == ["Job 4", "Job 3"]
        assert status == "1 older not matching left. `python -m hh review` for more."
        bot, status = self.go(factory, size=2)
        assert [t.splitlines()[0] for _, t in bot.sent] == ["Job 1"]
        assert "last one" in status
        bot, status = self.go(factory, size=2)
        assert bot.sent == [] and "last one" in status

    def test_only_not_matching_vacancies_are_shown(self):
        bot, _ = self.go(_rejected_factory())
        assert [t.splitlines()[0] for _, t in bot.sent] == ["Job 4", "Job 3", "Job 1"]  # not 2 (match), not 5 (pending)

    def test_restart_begins_from_the_newest(self):
        factory = _rejected_factory()
        self.go(factory, size=2)
        bot, _ = self.go(factory, size=2, restart=True)
        assert [t.splitlines()[0] for _, t in bot.sent] == ["Job 4", "Job 3"]

    def test_same_publication_time_is_still_paged_by_id(self):
        factory = _match_factory()
        for i in (1, 2, 3):
            _add_match(factory, i, matching=False)  # all published at the same moment
        seen = []
        for _ in range(3):
            bot, _ = self.go(factory, size=1)
            seen += [t.splitlines()[0] for _, t in bot.sent]
        assert seen == ["Job 3", "Job 2", "Job 1"]

    def test_nothing_rejected_yet(self):
        bot, status = self.go(_match_factory())
        assert bot.sent == [] and status == "No rejected vacancies yet."

    def test_failed_send_keeps_the_cursor_on_the_last_delivered(self):
        factory = _rejected_factory()
        bot = FakeBot(fail_first=True)
        _, status = self.go(factory, bot=bot)
        assert bot.sent == [] and "Could not send" in status
        bot, _ = self.go(factory)
        assert [t.splitlines()[0] for _, t in bot.sent][0] == "Job 4"  # nothing was skipped

    def test_broken_cursor_starts_over(self):
        factory = _rejected_factory()
        with factory() as s:
            db.set_state(s, delivery.REVIEW_CURSOR, "garbage")
            s.commit()
        bot, _ = self.go(factory)
        assert bot.sent[0][1].startswith("Job 4")


# --- Telegram groups ------------------------------------------------------------------

def _add_post(factory, mid, matching=True, sent=False, **over):
    fields = {"chat_title": "Python Jobs", "url": f"https://t.me/c/1/{mid}", "sender": "@anna",
              "posted_at": datetime.datetime(2026, 12, 17, mid % 24),
              "contacts": {"handles": ["@hr_bob"], "emails": ["hr@acme.io"]}}
    with factory() as s:
        db.add_tg_vacancy(s, -1001, mid, f"We hire a Python developer, remote #{mid}", f"h{mid}", **{**fields, **over})
        post_id = s.query(db.TgVacancy).filter_by(message_id=mid).one().id
        if matching is not None:
            db.set_tg_vacancy_check(s, post_id, True, "Python dev", "Acme", "a job offer", "m")
            db.set_tg_match(s, post_id, matching, "Python and remote fit", 91, "m")
        if sent:
            db.mark_tg_sent(s, post_id)
        s.commit()


def _post(**over):
    fields = dict(id=1, chat_id=-1001, message_id=1, text="We hire", chat_title="Python Jobs", url="https://t.me/c/1/1",
                  sender="@anna", contacts={"handles": ["@hr_bob"], "emails": ["hr@acme.io"], "phones": ["+79991234567"]},
                  title="Python dev", employer_name="Acme", match_score=91, match_reason="fits")
    return db.TgVacancy(**{**fields, **over})


class TestFormatTgMatch:
    def test_has_title_company_group_reason_post_contacts_and_link(self):
        text = messages.format_tg_match(_post())
        assert text.splitlines()[:3] == ["Python dev", "Acme", "in Python Jobs"]
        assert "91/100: fits" in text and "We hire" in text
        assert "Contacts in the post: @anna, @hr_bob, hr@acme.io, +79991234567" in text
        assert text.endswith("https://t.me/c/1/1")

    def test_company_contacts_and_letter(self):
        from hh.contacts import Contacts

        text = messages.format_tg_match(_post(), Contacts(website="https://acme.io/", emails=["info@acme.io"]), ("Привет", "Hello"))
        assert "Company contacts:\nsite: https://acme.io/" in text
        assert text.index("https://t.me/c/1/1") < text.index("Сопроводительное письмо (RU):\nПривет")
        assert text.endswith("Cover letter (EN):\nHello")

    def test_missing_fields_leave_no_gaps(self):
        text = messages.format_tg_match(_post(title=None, employer_name=None, chat_title=None, sender=None,
                                           contacts=None, url=None, match_score=None, match_reason=None))
        assert text.startswith("Vacancy from Telegram\n\nmatch:") and "\n\n\n" not in text
        assert "Contacts in the post" not in text

    def test_long_post_is_excerpted_and_whole_message_fits(self):
        text = messages.format_tg_match(_post(text="x" * 9000))
        assert "..." in text and len(text) <= messages.TELEGRAM_TEXT_LIMIT

    def test_letter_that_does_not_fit_is_dropped_whole(self):
        assert "Cover letter" not in messages.format_tg_match(_post(), None, ("а" * 3000, "b" * 3000))


class TestSendTgMatches:
    def test_sends_unsent_matches_and_marks_them(self):
        factory = _match_factory()
        _add_post(factory, 1)
        _add_post(factory, 2)
        bot = FakeBot()
        assert run(delivery.send_tg_matches(bot, ADMIN, factory, pause=0)) == 2
        assert all(t.startswith("Python dev\nAcme") for _, t in bot.sent)
        assert run(delivery.send_tg_matches(bot, ADMIN, factory, pause=0)) == 0   # never twice

    def test_rejected_unjudged_and_sent_are_skipped(self):
        factory = _match_factory()
        _add_post(factory, 1, matching=False)
        _add_post(factory, 2, matching=None)
        _add_post(factory, 3, sent=True)
        assert run(delivery.send_tg_matches(FakeBot(), ADMIN, factory, pause=0)) == 0

    def test_failed_send_leaves_it_for_next_time(self):
        factory = _match_factory()
        _add_post(factory, 1)
        bot = FakeBot(fail_first=True)
        assert run(delivery.send_tg_matches(bot, ADMIN, factory, pause=0)) == 0
        assert run(delivery.send_tg_matches(bot, ADMIN, factory, pause=0)) == 1

    def test_company_contacts_cover_letter_and_their_failures(self, monkeypatch):
        from hh import contacts as hhcontacts

        factory = _match_factory()
        _add_post(factory, 1)
        monkeypatch.setattr(hhcontacts, "contacts_for_tg_vacancy",
                            lambda f, vid: hhcontacts.Contacts(website="https://acme.io/"))
        bot = FakeBot()
        run(delivery.send_tg_matches(bot, ADMIN, factory, pause=0, letter_fn=lambda v: ("Привет", "Hello")))
        assert "site: https://acme.io/" in bot.sent[0][1] and "Hello" in bot.sent[0][1]

        _add_post(factory, 2)
        monkeypatch.setattr(hhcontacts, "contacts_for_tg_vacancy", lambda f, vid: 1 / 0)

        def boom(v):
            raise RuntimeError("llm down")

        assert run(delivery.send_tg_matches(bot, ADMIN, factory, pause=0, letter_fn=boom)) == 1
        assert "Company contacts" not in bot.sent[1][1] and "Cover letter" not in bot.sent[1][1]
