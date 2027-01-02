import asyncio
import datetime
import json
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import sessionmaker

from hh import db, matcher
from hh.matcher import MatchConfigError, MatchResult, Verdict, parse_verdict

CV = "CV TEXT: Python developer, remote"


def answer(is_matching=True, score=80, reason="fits"):
    return json.dumps({"is_matching": is_matching, "score": score, "reason": reason})


class FakeLLM:
    """OpenAI-shaped client. `answers`: vacancy title -> answer text or Exception."""

    def __init__(self, answers=None, default=None):
        self.answers, self.default = answers or {}, default or answer()
        self.calls = []
        self.chat = SimpleNamespace(completions=self)
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        self.closed = True

    async def create(self, model, messages):
        await asyncio.sleep(0)
        self.calls.append((model, messages))
        title = messages[1]["content"].splitlines()[0].removeprefix("Title: ")
        value = self.answers.get(title, self.default)
        if isinstance(value, Exception):
            raise value
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=value))])


@pytest.fixture
def factory():
    engine = db.make_engine("sqlite://")
    db.init_db(engine)
    return sessionmaker(engine, expire_on_commit=False)


def add(factory, *ids, **over):
    with factory() as s:
        for i in ids:
            data = {"id": i, "url": f"https://hh.ru/vacancy/{i}", "title": f"v{i}", "description": "d"}
            db.upsert_vacancy(s, {**data, **over}, search_query="q")
        s.commit()


def get(factory, i):
    with factory() as s:
        return s.get(db.Vacancy, i)


class TestParseVerdict:
    def test_plain_json(self):
        assert parse_verdict(answer(True, 85, "good")) == Verdict(True, 85, "good")

    def test_json_inside_prose_and_fences(self):
        text = "Sure!\n```json\n" + answer(False, 20, "needs PHP") + "\n```"
        assert parse_verdict(text) == Verdict(False, 20, "needs PHP")

    def test_score_is_clamped_and_rounded(self):
        assert parse_verdict(answer(True, 250)).score == 100
        assert parse_verdict(answer(True, -5)).score == 0
        assert parse_verdict(answer(True, 71.6)).score == 72
        assert parse_verdict(answer(True, "64")).score == 64

    def test_missing_or_bad_score_is_none(self):
        assert parse_verdict('{"is_matching": true, "reason": "x"}').score is None
        assert parse_verdict('{"is_matching": true, "score": "high"}').score is None

    def test_string_booleans_are_accepted(self):
        assert parse_verdict('{"is_matching": "false"}').is_matching is False
        assert parse_verdict('{"is_matching": "Yes"}').is_matching is True

    @pytest.mark.parametrize("text", [
        "", "no json here", "{broken", '{"score": 80}', '{"is_matching": null}', '{"is_matching": 1}',
    ])
    def test_unusable_answers_raise(self, text):
        with pytest.raises(ValueError):
            parse_verdict(text)


class TestDescribeVacancy:
    def test_contains_the_useful_fields(self, factory):
        add(factory, 1, employer_name="Acme", area="Moscow", work_formats=["REMOTE"],
            key_skills=["Django", "SQL"], salary_from=200000, salary_to=300000,
            salary_currency="RUR", salary_gross=False, experience="3-6 years")
        text = matcher.describe_vacancy(get(factory, 1))
        for part in ("Title: v1", "Acme", "Moscow", "REMOTE", "Django, SQL", "200000 - 300000 RUR", "net", "3-6 years"):
            assert part in text

    def test_long_description_is_cut(self, factory):
        add(factory, 1, description="x" * 20000)
        assert len(matcher.describe_vacancy(get(factory, 1))) < matcher.DESCRIPTION_LIMIT + 500

    def test_missing_fields_do_not_break(self, factory):
        add(factory, 1)
        assert "Salary: not specified" in matcher.describe_vacancy(get(factory, 1))


class TestEvaluate:
    def test_cv_is_in_the_system_prompt_and_vacancy_in_the_user_message(self, factory):
        add(factory, 1)
        llm = FakeLLM()
        verdict = asyncio.run(matcher.evaluate(llm, "m1", CV, get(factory, 1)))
        model, messages = llm.calls[0]
        assert model == "m1" and verdict.is_matching is True
        assert messages[0]["role"] == "system" and CV in messages[0]["content"]
        assert messages[1]["role"] == "user" and "Title: v1" in messages[1]["content"]


class TestCoverLetter:
    LETTER = json.dumps({"ru": "Здравствуйте! Я Python-разработчик.", "en": "Hello! I am a Python developer."})

    def test_parse(self):
        assert matcher.parse_cover_letter(f"```json\n{self.LETTER}\n```") == (
            "Здравствуйте! Я Python-разработчик.", "Hello! I am a Python developer.")

    @pytest.mark.parametrize("text", ["no json", "{bad", '{"ru": "только русский"}', '{"ru": "", "en": "x"}'])
    def test_unusable_answers_raise(self, text):
        with pytest.raises(ValueError):
            matcher.parse_cover_letter(text)

    def test_client_is_closed_after_a_letter(self, factory, monkeypatch, tmp_path):
        llm = FakeLLM(default=self.LETTER)
        (tmp_path / "cv.txt").write_text(CV)
        monkeypatch.setenv("CV_PATH", str(tmp_path / "cv.txt"))
        monkeypatch.setattr(matcher, "make_client", lambda: llm)
        add(factory, 1)
        matcher.cover_letter_for(get(factory, 1))
        assert llm.closed

    def test_cv_and_vacancy_are_sent_and_both_languages_come_back(self, factory):
        add(factory, 1)
        llm = FakeLLM(default=self.LETTER)
        ru, en = asyncio.run(matcher.write_cover_letter(llm, "m1", CV, get(factory, 1)))
        model, messages = llm.calls[0]
        assert model == "m1" and ru.startswith("Здравствуйте") and en.startswith("Hello")
        assert CV in messages[0]["content"] and "Title: v1" in messages[1]["content"]


class TestMatchPending:
    def test_stores_verdicts(self, factory):
        add(factory, 1, 2)
        llm = FakeLLM({"v1": answer(True, 90, "great"), "v2": answer(False, 15, "needs Go")})
        result = matcher.match_pending(llm, "gpt-x", CV, factory)

        assert (result.evaluated, result.matched, result.rejected, result.failed, result.remaining) == (2, 1, 1, 0, 0)
        a, b = get(factory, 1), get(factory, 2)
        assert (a.is_matching, a.match_score, a.match_reason, a.matched_by) == (True, 90, "great", "gpt-x")
        assert (b.is_matching, b.match_score, b.match_reason) == (False, 15, "needs Go")
        assert a.matched_at is not None
        assert a.sent_to_tg is False  # sending is a separate step
        assert llm.closed  # its connections cannot outlive the event loop

    def test_already_judged_vacancies_are_skipped(self, factory):
        add(factory, 1, 2)
        with factory() as s:
            db.set_match(s, 1, False, reason="old", score=1, model="old")
            s.commit()
        llm = FakeLLM()
        matcher.match_pending(llm, "m", CV, factory)
        assert len(llm.calls) == 1
        assert get(factory, 1).match_reason == "old"

    def test_failed_vacancy_stays_pending_and_others_continue(self, factory):
        add(factory, 1, 2, 3)
        llm = FakeLLM({"v2": ConnectionError("down")})
        result = matcher.match_pending(llm, "m", CV, factory)
        assert (result.evaluated, result.failed, result.remaining) == (2, 1, 1)
        assert get(factory, 2).is_matching is None
        assert get(factory, 1).is_matching is True and get(factory, 3).is_matching is True

    def test_unparsable_answer_counts_as_failed(self, factory):
        add(factory, 1)
        result = matcher.match_pending(FakeLLM(default="I cannot decide"), "m", CV, factory)
        assert (result.evaluated, result.failed) == (0, 1)
        assert get(factory, 1).is_matching is None

    def test_a_dead_endpoint_stops_early(self, factory):
        add(factory, *range(1, 11))
        llm = FakeLLM(default=ConnectionError("down"))
        result = matcher.match_pending(llm, "m", CV, factory, max_failures=3, concurrency=1)
        assert result.aborted and result.failed == 3 and len(llm.calls) == 3
        assert result.remaining == 10
        assert "Stopped early" in result.summary()
        assert "Last error: ConnectionError: down" in result.summary()

    def test_a_success_resets_the_failure_streak(self, factory):
        add(factory, 1, 2, 3, 4, 5)
        err = ConnectionError("x")
        llm = FakeLLM({"v1": err, "v2": err, "v4": err, "v5": err})  # v3 succeeds in the middle
        result = matcher.match_pending(llm, "m", CV, factory, max_failures=3, concurrency=1)
        assert not result.aborted and (result.evaluated, result.failed) == (1, 4)

    def test_requests_run_concurrently_up_to_the_limit(self, factory):
        add(factory, *range(1, 26))

        class Counting(FakeLLM):
            active = peak = 0

            async def create(self, model, messages):
                self.active += 1
                self.peak = max(self.peak, self.active)
                await asyncio.sleep(0.01)
                self.active -= 1
                return await super().create(model, messages)

        llm = Counting()
        result = matcher.match_pending(llm, "m", CV, factory, limit=25, concurrency=10)
        assert result.evaluated == 25 and llm.peak == 10

    def test_limit_bounds_one_run(self, factory):
        add(factory, 1, 2, 3)
        llm = FakeLLM()
        result = matcher.match_pending(llm, "m", CV, factory, limit=2)
        assert len(llm.calls) == 2 and result.remaining == 1
        assert "1 still waiting" in result.summary()

    def test_newest_vacancies_go_first(self, factory):
        from datetime import datetime
        add(factory, 1, published_at=datetime(2026, 1, 1))
        add(factory, 2, published_at=datetime(2026, 6, 1))
        llm = FakeLLM()
        matcher.match_pending(llm, "m", CV, factory, limit=1)
        assert get(factory, 2).is_matching is True and get(factory, 1).is_matching is None


class TestSummary:
    def test_summary_mentions_the_counts(self):
        text = MatchResult(evaluated=5, matched=2, failed=1, remaining=1).summary()
        assert "5 vacancies" in text and "2 match" in text and "3 do not" in text
        assert "1 could not be checked" in text and "1 still waiting" in text


class TestConfig:
    def test_load_cv(self, tmp_path):
        path = tmp_path / "cv.txt"
        path.write_text("  my cv \n", encoding="utf-8")
        assert matcher.load_cv(path) == "my cv"

    def test_cv_path_from_env(self, tmp_path, monkeypatch):
        path = tmp_path / "other.txt"
        path.write_text("env cv", encoding="utf-8")
        monkeypatch.setenv("CV_PATH", str(path))
        assert matcher.load_cv() == "env cv"

    def test_missing_or_empty_cv(self, tmp_path):
        with pytest.raises(MatchConfigError, match="not found"):
            matcher.load_cv(tmp_path / "nope.txt")
        (tmp_path / "empty.txt").write_text("  \n")
        with pytest.raises(MatchConfigError, match="empty"):
            matcher.load_cv(tmp_path / "empty.txt")

    def test_client_needs_a_key(self, monkeypatch):
        monkeypatch.delenv("OPENAI_KEY", raising=False)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        with pytest.raises(MatchConfigError, match="OPENAI_KEY"):
            matcher.make_client()

    def test_client_uses_key_and_base_url(self, monkeypatch):
        monkeypatch.setenv("OPENAI_KEY", "sk-test")
        monkeypatch.setenv("AI_BASE_URL", "http://127.0.0.1:9/v1")
        client = matcher.make_client()
        assert client.api_key == "sk-test"
        assert str(client.base_url).startswith("http://127.0.0.1:9/v1")


class TestRunJob:
    @pytest.fixture(autouse=True)
    def use_memory_db(self, factory, monkeypatch):
        monkeypatch.setattr(db, "Session", factory)
        monkeypatch.setattr(db, "init_db", lambda bind=None: None)

    @pytest.fixture
    def cv_file(self, tmp_path, monkeypatch):
        path = tmp_path / "cv.txt"
        path.write_text(CV, encoding="utf-8")
        monkeypatch.setattr(matcher, "DEFAULT_CV_PATH", path)
        return path

    def test_nothing_pending_needs_no_api_key(self, cv_file, monkeypatch):
        monkeypatch.delenv("OPENAI_KEY", raising=False)
        result = matcher.run_job()
        assert result.evaluated == 0 and result.failed == 0

    def test_missing_cv_raises_even_when_nothing_is_pending(self, tmp_path, monkeypatch):
        monkeypatch.setattr(matcher, "DEFAULT_CV_PATH", tmp_path / "CV.txt")
        with pytest.raises(MatchConfigError) as e:
            matcher.run_job()
        assert "CV.txt" in str(e.value) and "plain text" in str(e.value)

    def test_empty_cv_raises(self, tmp_path, monkeypatch):
        path = tmp_path / "CV.txt"
        path.write_text("\n")
        monkeypatch.setattr(matcher, "DEFAULT_CV_PATH", path)
        with pytest.raises(MatchConfigError, match="empty"):
            matcher.run_job()

    def test_pending_without_a_key_is_a_clear_error(self, factory, cv_file, monkeypatch):
        add(factory, 1)
        monkeypatch.delenv("OPENAI_KEY", raising=False)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        with pytest.raises(MatchConfigError):
            matcher.run_job()

    def test_runs_with_env_config(self, factory, tmp_path, monkeypatch):
        add(factory, 1, 2, 3)
        cv = tmp_path / "cv.txt"
        cv.write_text(CV, encoding="utf-8")
        llm = FakeLLM()
        monkeypatch.setenv("CV_PATH", str(cv))
        monkeypatch.setenv("OPENAI_MODEL", "my-model")
        monkeypatch.setenv("HH_MATCH_LIMIT", "2")
        monkeypatch.setattr(matcher, "make_client", lambda: llm)
        result = matcher.run_job()
        assert result.evaluated == 2 and result.remaining == 1
        assert llm.calls[0][0] == "my-model" and CV in llm.calls[0][1][0]["content"]


def check_answer(**over):
    data = {"is_vacancy": True, "title": "Python dev", "company": "Acme", "reason": "a job offer"}
    return json.dumps({**data, **over})


class PostLLM(FakeLLM):
    """FakeLLM keyed by the first line of the user message ('Group: ...').

    Answers step 1 (classification) with `check_answer`, step 2 (CV match) with the hh-style `answer`.
    """

    def __init__(self, answers=None, checks=None):
        super().__init__(answers)
        self.checks = checks or {}

    async def create(self, model, messages):
        await asyncio.sleep(0)
        self.calls.append((model, messages))
        first = messages[1]["content"].splitlines()[0]
        if messages[0]["content"].startswith(matcher.TG_CLASSIFY_PROMPT):
            value = self.checks.get(first, check_answer())
        else:
            value = self.answers.get(first, answer())
        if isinstance(value, Exception):
            raise value
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=value))])

    def steps(self):
        return ["classify" if m[0]["content"].startswith(matcher.TG_CLASSIFY_PROMPT) else "match" for _, m in self.calls]


def add_post(factory, *ids, vacancy=None, **over):
    """Telegram messages. `vacancy` True / False sets the step-1 verdict (None = not checked yet)."""
    with factory() as s:
        for i in ids:
            v = db.add_tg_vacancy(s, -1001, i, over.pop("text", f"hiring python dev #{i}"), f"h{i}",
                                  chat_title=f"G{i}", sender="@anna", posted_at=datetime.datetime(2026, 12, 17, i), **over)
            if vacancy is not None:
                db.set_tg_vacancy_check(s, v.id, vacancy, "Python dev", "Acme")
        s.commit()


def get_post(factory, i):
    with factory() as s:
        return s.query(db.TgVacancy).filter_by(message_id=i).one()


class TestDescribePost:
    def test_message_only(self):
        v = SimpleNamespace(chat_title="Jobs", sender="@anna", text="We hire", linked_text=None)
        assert matcher.describe_post(v) == "Group: Jobs\nPosted by: @anna\n\nMessage:\nWe hire"
        assert "Group: -" in matcher.describe_post(SimpleNamespace(chat_title=None, sender=None, text=None))

    def test_the_linked_page_follows_the_message(self):
        v = SimpleNamespace(chat_title="Jobs", sender="@anna", text="Python dev, details in the link",
                            linked_text="[https://teletype.in/@a/b]\nRemote, 300k")
        text = matcher.describe_post(v)
        assert text.endswith("Message:\nPython dev, details in the link\n\nPage linked from the message:\n"
                             "[https://teletype.in/@a/b]\nRemote, 300k")

    def test_long_parts_are_cut(self):
        v = SimpleNamespace(chat_title="", sender="", text="Q" * 10000, linked_text="Z" * 20000)
        text = matcher.describe_post(v)
        assert text.count("Q") == matcher.POST_TEXT_LIMIT and text.count("Z") == matcher.DESCRIPTION_LIMIT
        assert text.endswith("[...]")


class TestParseClassification:
    def test_vacancy(self):
        c = matcher.parse_classification(check_answer())
        assert (c.is_vacancy, c.title, c.company, c.reason) == (True, "Python dev", "Acme", "a job offer")

    def test_not_a_vacancy_and_missing_company(self):
        c = matcher.parse_classification(f"```json\n{check_answer(is_vacancy=False, company=None, title='')}\n```")
        assert (c.is_vacancy, c.title, c.company) == (False, "", "")

    def test_string_booleans_are_accepted(self):
        assert matcher.parse_classification(check_answer(is_vacancy="yes")).is_vacancy is True
        assert matcher.parse_classification(check_answer(is_vacancy="No")).is_vacancy is False

    @pytest.mark.parametrize("text", ["no json", "{not json}", '{"title": "x"}', '{"is_vacancy": "maybe"}'])
    def test_unusable_answers_raise(self, text):
        with pytest.raises(ValueError):
            matcher.parse_classification(text)


class TestTelegramSteps:
    def test_step_one_sends_no_cv(self, factory):
        add_post(factory, 1)
        llm = PostLLM()
        c = asyncio.run(matcher.classify_post(llm, "m", CV, get_post(factory, 1)))
        _, (system, user) = llm.calls[0]
        assert CV not in system["content"] and system["content"] == matcher.TG_CLASSIFY_PROMPT
        assert "hiring python dev #1" in user["content"] and c.is_vacancy

    def test_step_two_is_the_normal_cv_match_over_the_post_text(self, factory):
        add_post(factory, 1, vacancy=True, linked_text="[https://teletype.in/@a/b]\nRemote")
        llm = PostLLM()
        v = asyncio.run(matcher.evaluate_post(llm, "m", CV, get_post(factory, 1)))
        _, (system, user) = llm.calls[0]
        assert system["content"] == matcher.SYSTEM_PROMPT + CV
        assert "Posted by: @anna" in user["content"] and "Remote" in user["content"] and v.is_matching

    def test_classification_stores_what_the_llm_read(self, factory):
        add_post(factory, 1, 2)
        llm = PostLLM(checks={"Group: G2": check_answer(is_vacancy=False, title="", company="", reason="a question")})
        result = matcher.match_pending(llm, "gpt-x", CV, factory, source=matcher.TG_CLASSIFY_SOURCE)
        assert (result.evaluated, result.matched, result.remaining) == (2, 1, 0)   # matched = vacancies
        yes, no = get_post(factory, 1), get_post(factory, 2)
        assert (yes.is_vacancy, yes.title, yes.employer_name, yes.is_matching) == (True, "Python dev", "Acme", None)
        assert (no.is_vacancy, no.employer_name, no.match_reason) == (False, None, "a question")

    def test_only_vacancies_go_to_the_cv_match(self, factory):
        add_post(factory, 1, vacancy=True)
        add_post(factory, 2, vacancy=False)
        add_post(factory, 3)                       # not sorted yet
        llm = PostLLM(answers={"Group: G1": answer(True, 77, "fits")})
        result = matcher.match_pending(llm, "gpt-x", CV, factory, source=matcher.TG_SOURCE)
        assert (result.evaluated, result.matched) == (1, 1) and len(llm.calls) == 1
        v = get_post(factory, 1)
        assert (v.is_matching, v.match_score, v.match_reason, v.matched_by, v.title) == (True, 77, "fits", "gpt-x", "Python dev")
        assert get_post(factory, 2).is_matching is None and get_post(factory, 3).is_matching is None

    def test_hh_vacancies_are_untouched_by_the_telegram_sources(self, factory):
        add(factory, 1)
        add_post(factory, 1)
        matcher.match_pending(PostLLM(), "m", CV, factory, source=matcher.TG_CLASSIFY_SOURCE)
        assert get(factory, 1).is_matching is None and get_post(factory, 1).is_vacancy is True

    def test_failed_post_stays_pending(self, factory):
        add_post(factory, 1, 2)
        llm = PostLLM(checks={"Group: G1": RuntimeError("boom")})
        result = matcher.match_pending(llm, "m", CV, factory, source=matcher.TG_CLASSIFY_SOURCE)
        assert (result.evaluated, result.failed, result.remaining) == (1, 1, 1)
        assert get_post(factory, 1).is_vacancy is None

    def test_cover_letter_uses_the_post_description(self, factory):
        add_post(factory, 1)
        llm = FakeLLM(default=json.dumps({"ru": "Привет", "en": "Hello"}))
        letter = asyncio.run(matcher.write_cover_letter(llm, "m", CV, get_post(factory, 1), matcher.describe_post))
        assert letter == ("Привет", "Hello") and "Posted by: @anna" in llm.calls[0][1][1]["content"]


class TestRunTgJob:
    @pytest.fixture(autouse=True)
    def setup(self, factory, tmp_path, monkeypatch):
        monkeypatch.setattr(db, "Session", factory)
        monkeypatch.setattr(db, "init_db", lambda bind=None: None)
        cv = tmp_path / "cv.txt"
        cv.write_text(CV, encoding="utf-8")
        monkeypatch.setenv("CV_PATH", str(cv))

    def test_nothing_pending_needs_no_key_and_says_nothing(self):
        result = matcher.run_tg_job()
        assert result.classified.evaluated == 0 and result.summary() == ""

    def test_missing_cv_is_reported_even_without_work(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CV_PATH", str(tmp_path / "nope.txt"))
        with pytest.raises(MatchConfigError):
            matcher.run_tg_job()

    def test_both_steps_run_in_order(self, factory, monkeypatch):
        add_post(factory, 1, 2, 3)
        llm = PostLLM(checks={"Group: G3": check_answer(is_vacancy=False)}, answers={"Group: G2": answer(False, 20, "no")})
        monkeypatch.setattr(matcher, "make_client", lambda: llm)
        result = matcher.run_tg_job()
        assert llm.steps() == ["classify"] * 3 + ["match"] * 2
        assert (result.classified.evaluated, result.classified.matched) == (3, 2)
        assert (result.matched.evaluated, result.matched.matched) == (2, 1)
        assert result.summary() == (
            "sorted 3 new messages: 2 are vacancies.\n"
            "checked 2 vacancies against the CV: 1 match, 1 do not.")
        assert [get_post(factory, i).is_matching for i in (1, 2, 3)] == [True, False, None]

    def test_vacancies_left_from_an_earlier_run_are_matched(self, factory, monkeypatch):
        add_post(factory, 1, vacancy=True)
        monkeypatch.setattr(matcher, "make_client", lambda: PostLLM())
        result = matcher.run_tg_job()
        assert result.classified.evaluated == 0 and result.matched.matched == 1
        assert result.summary().startswith("checked 1 vacancies against the CV")

    def test_match_limit_applies_to_step_two_only(self, factory, monkeypatch):
        add_post(factory, 1, 2, 3)
        monkeypatch.setenv("HH_MATCH_LIMIT", "1")
        monkeypatch.setattr(matcher, "make_client", lambda: PostLLM())
        result = matcher.run_tg_job()
        assert (result.classified.evaluated, result.matched.evaluated, result.matched.remaining) == (3, 1, 2)

    def test_a_dead_endpoint_skips_step_two(self, factory, monkeypatch):
        add_post(factory, *range(1, 8), vacancy=None)
        add_post(factory, 20, vacancy=True)
        llm = PostLLM(checks={f"Group: G{i}": RuntimeError("down") for i in range(1, 8)})
        monkeypatch.setattr(matcher, "make_client", lambda: llm)
        result = matcher.run_tg_job()
        assert result.classified.aborted and result.matched.evaluated == 0 and "match" not in llm.steps()
        assert "Stopped early" in result.summary() and "Last error: RuntimeError: down" in result.summary()

    def test_without_a_key_it_is_a_clear_error(self, factory, monkeypatch):
        add_post(factory, 1)
        with pytest.raises(MatchConfigError):
            matcher.run_tg_job()
