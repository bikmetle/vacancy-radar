import asyncio
import datetime
import json

import pytest
from aiogram import Bot, Dispatcher
from aiogram.types import Chat, Message, Update, User

from hh import bot as hhbot
from hh import messages
from hh import delivery
from hh import scanner as hhscanner
from hh import contacts as hhcontacts
from hh import bridge

ADMIN = 4242
OTHER = 999


@pytest.fixture
def replies(monkeypatch):
    sent = []

    async def fake_reply(self, text, **kwargs):
        sent.append(text)

    monkeypatch.setattr(Message, "reply", fake_reply)
    return sent


@pytest.fixture
def dispatcher(async_redis, keys):
    dp = Dispatcher()
    dp.include_router(hhbot.build_router(async_redis, keys, ADMIN))
    return dp


class Chatter:
    """Feeds fake Telegram updates into the dispatcher."""

    def __init__(self, dp):
        self.dp, self.bot, self.n = dp, Bot("123456:TESTTOKEN"), 0

    async def say(self, text, reply_to=None, user=ADMIN):
        self.n += 1
        chat, now = Chat(id=user, type="private"), datetime.datetime.now()
        message = Message(
            message_id=9000 + self.n, date=now, chat=chat,
            from_user=User(id=user, is_bot=False, first_name="x"), text=text,
            reply_to_message=Message(message_id=reply_to, date=now, chat=chat) if reply_to else None,
        )
        await self.dp.feed_update(self.bot, Update(update_id=self.n, message=message).as_(self.bot))


def run(coro):
    return asyncio.run(coro)


class TestReplyHandler:
    async def scenario(self, dispatcher, async_redis, keys, *, waiting=True, request_msg=77, **say):
        if request_msg:
            await async_redis.set(keys.code_msg(request_msg), "1")
        if waiting:
            await async_redis.set(keys.waiting, "1")
        await Chatter(dispatcher).say(**say)
        return await async_redis.lrange(keys.codes, 0, -1)

    def test_valid_reply_queues_code(self, dispatcher, async_redis, keys, replies):
        queued = run(self.scenario(dispatcher, async_redis, keys, text=" 1234 ", reply_to=77))
        assert queued == ["1234"]
        assert replies == ["Code received, trying to log in..."]

    def test_reply_to_a_different_message_is_refused(self, dispatcher, async_redis, keys, replies):
        queued = run(self.scenario(dispatcher, async_redis, keys, text="1234", reply_to=55))
        assert queued == [] and "not a code request" in replies[0]

    @pytest.mark.parametrize("text", ["abcd", "12", "123456789", "12 34"])
    def test_bad_format_is_refused(self, dispatcher, async_redis, keys, replies, text):
        queued = run(self.scenario(dispatcher, async_redis, keys, text=text, reply_to=77))
        assert queued == [] and "4-8 digits" in replies[0]

    def test_refused_when_no_login_is_waiting(self, dispatcher, async_redis, keys, replies):
        queued = run(self.scenario(dispatcher, async_redis, keys, waiting=False, text="1234", reply_to=77))
        assert queued == [] and "No login is waiting" in replies[0]

    def test_plain_message_gets_a_hint(self, dispatcher, async_redis, keys, replies):
        queued = run(self.scenario(dispatcher, async_redis, keys, text="hello"))
        assert queued == [] and "reply to the message" in replies[0]

    def test_other_users_are_ignored(self, dispatcher, async_redis, keys, replies):
        queued = run(self.scenario(dispatcher, async_redis, keys, text="1234", reply_to=77, user=OTHER))
        assert queued == [] and replies == []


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


class TestOutbox:
    def test_drain_sends_in_order_and_remembers_code_requests(self, tg, async_redis, keys):
        tg.send("info")
        tg.send("enter code", expects_code=True)
        fake = FakeBot()
        sent = run(hhbot.drain_outbox(fake, async_redis, keys, ADMIN))
        assert sent == 2
        assert [t for _, t in fake.sent] == ["info", "enter code"]

        async def check():
            assert not await async_redis.exists(keys.code_msg(501))   # plain message
            assert await async_redis.exists(keys.code_msg(502))       # code request
            assert 0 < await async_redis.ttl(keys.code_msg(502)) <= bridge.CODE_MSG_TTL
            assert await async_redis.llen(keys.outbox) == 0

        run(check())

    def test_failed_send_keeps_message_and_order(self, tg, async_redis, keys):
        tg.send("first")
        tg.send("second")
        fake = FakeBot(fail_first=True)

        async def go():
            assert await hhbot.drain_outbox(fake, async_redis, keys, ADMIN) == 0
            assert await async_redis.llen(keys.outbox) == 2
            assert await hhbot.drain_outbox(fake, async_redis, keys, ADMIN) == 2

        run(go())
        assert [t for _, t in fake.sent] == ["first", "second"]

    def test_poller_picks_up_new_messages_periodically(self, tg, async_redis, keys):
        fake = FakeBot()

        async def go():
            task = asyncio.create_task(hhbot.poll_outbox(fake, async_redis, keys, ADMIN, interval=0.02))
            await asyncio.sleep(0.1)
            assert fake.sent == []
            await async_redis.lpush(keys.outbox, json.dumps({"text": "late", "expects_code": False}))
            await asyncio.sleep(0.1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        run(go())
        assert [t for _, t in fake.sent] == ["late"]

    def test_poller_survives_errors(self, async_redis, keys, monkeypatch):
        calls = []

        async def flaky(*args):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("redis hiccup")

        monkeypatch.setattr(hhbot, "drain_outbox", flaky)

        async def go():
            task = asyncio.create_task(hhbot.poll_outbox(None, async_redis, keys, ADMIN, interval=0.01))
            await asyncio.sleep(0.1)
            task.cancel()

        run(go())
        assert len(calls) > 1


class TestConfig:
    def test_missing_token(self, monkeypatch):
        monkeypatch.setattr(hhbot.os, "getenv", lambda k, d="": {"TG_ADMIN_ID": "1"}.get(k, d))
        with pytest.raises(hhbot.ConfigError, match="TG_BOT_TOKEN"):
            hhbot.read_config()

    @pytest.mark.parametrize("admin", ["", "abc"])
    def test_bad_admin_id(self, monkeypatch, admin):
        env = {"TG_BOT_TOKEN": "t", "TG_ADMIN_ID": admin}
        monkeypatch.setattr(hhbot.os, "getenv", lambda k, d="": env.get(k, d))
        with pytest.raises(hhbot.ConfigError, match="TG_ADMIN_ID"):
            hhbot.read_config()

    def test_ok(self, monkeypatch):
        env = {"TG_BOT_TOKEN": " t ", "TG_ADMIN_ID": "42", "REDIS_URL": "redis://r"}
        monkeypatch.setattr(hhbot.os, "getenv", lambda k, d="": env.get(k, d))
        assert hhbot.read_config() == ("t", 42, "redis://r")


class RecordingBot(FakeBot):
    pass


def utc(hour, minute=0, day=17):
    return datetime.datetime(2026, 12, day, hour, minute, tzinfo=datetime.timezone.utc).timestamp()


class TestScanner:
    def make(self, async_redis, keys, scan_fn, **kwargs):
        bot = RecordingBot()
        return hhscanner.Scanner(bot, async_redis, keys, ADMIN, scan_fn=scan_fn, **kwargs), bot

    def test_run_reports_summary_and_records_time(self, async_redis, keys):
        scanner, bot = self.make(async_redis, keys, lambda: "3 new")

        async def go():
            await scanner.run("Scan")
            assert await async_redis.get(keys.last_scan) is not None

        run(go())
        assert [t for _, t in bot.sent] == ["Scan: 3 new"]
        assert scanner.running is False

    def test_failure_is_reported_and_still_recorded(self, async_redis, keys):
        def boom():
            raise RuntimeError("login failed: giving up")

        scanner, bot = self.make(async_redis, keys, boom)

        async def go():
            await scanner.run("Scheduled scan")
            assert await async_redis.get(keys.last_scan) is not None

        run(go())
        assert bot.sent[0][1] == "Scheduled scan failed: login failed: giving up"
        assert scanner.running is False

    def test_second_scan_is_refused_while_running(self, async_redis, keys):
        import threading

        gate = threading.Event()
        scanner, bot = self.make(async_redis, keys, lambda: gate.wait(5) and "done")

        async def go():
            assert scanner.spawn("Scan") is True
            assert scanner.running is True
            assert scanner.spawn("Scan") is False       # refused immediately, no race
            await scanner.run("Scan")                    # also a no-op
            gate.set()
            while scanner.running:
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.05)

        run(go())
        assert [t for _, t in bot.sent] == ["Scan: done"]

    def test_scan_runs_in_a_thread_so_the_loop_stays_responsive(self, async_redis, keys):
        import threading
        import time

        gate = threading.Event()
        scanner, _ = self.make(async_redis, keys, lambda: gate.wait(5) and "done")

        async def go():
            scanner.spawn("Scan")
            started = time.monotonic()
            await asyncio.sleep(0.05)                    # would stall if scan_fn blocked the loop
            assert time.monotonic() - started < 1
            gate.set()
            while scanner.running:
                await asyncio.sleep(0.01)

        run(go())

    def test_seconds_until_due(self, async_redis, keys):
        now = [utc(8)]
        scanner, _ = self.make(async_redis, keys, lambda: "x", clock=lambda: now[0])

        async def due(last):
            await async_redis.set(keys.last_scan, str(last))
            return await scanner.seconds_until_due()

        async def go():
            assert await scanner.seconds_until_due() == 0           # never ran
            assert await due(utc(6, 1)) == 2 * 3600                 # 06:00 done, next is 10:00
            assert await due(utc(5, 59)) == 0                       # 06:00 was missed
            now[0] = utc(11)
            assert await due(utc(10, 1)) == 19 * 3600               # next is tomorrow 06:00
            now[0] = utc(3)
            assert await due(utc(10, 1, day=16)) == 3 * 3600        # done yesterday at 10:00
            assert await due(utc(7, day=16)) == 0                   # yesterday's 10:00 was missed

        run(go())

    def test_records_the_start_time(self, async_redis, keys):
        now = [utc(6)]

        def slow_scan():
            now[0] = utc(10, 5)                                     # still running at the next time
            return "ok"

        scanner, _ = self.make(async_redis, keys, slow_scan, clock=lambda: now[0])

        async def go():
            await scanner.run("Scan")
            assert await scanner.seconds_until_due() == 0

        run(go())


class TestScanTimes:
    def test_default(self, monkeypatch):
        monkeypatch.delenv("HH_SCAN_TIMES", raising=False)
        assert hhscanner.scan_times() == (datetime.time(6), datetime.time(10))

    def test_from_env(self, monkeypatch):
        monkeypatch.setenv("HH_SCAN_TIMES", "18:30, 07:00")
        assert hhscanner.scan_times() == (datetime.time(7), datetime.time(18, 30))

    @pytest.mark.parametrize("value", ["6am", "25:00", "06:00,"])
    def test_invalid(self, monkeypatch, value):
        monkeypatch.setenv("HH_SCAN_TIMES", value)
        with pytest.raises(hhbot.ConfigError, match="HH_SCAN_TIMES"):
            hhscanner.scan_times()


class TestCheckCommand:
    @pytest.fixture
    def setup(self, async_redis, keys, replies):
        import threading

        gate = threading.Event()
        bot = RecordingBot()
        scanner = hhscanner.Scanner(bot, async_redis, keys, ADMIN, scan_fn=lambda: gate.wait(5) and "2 new")
        dp = Dispatcher()
        dp.include_router(hhbot.build_router(async_redis, keys, ADMIN, scanner))
        return Chatter(dp), scanner, bot, gate

    def test_check_starts_a_scan_and_reports_back(self, setup, replies):
        chat, scanner, bot, gate = setup

        async def go():
            await chat.say("/check")
            assert scanner.running
            gate.set()
            while scanner.running:
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.05)

        run(go())
        assert "Scan started" in replies[0]
        assert [t for _, t in bot.sent] == ["Scan: 2 new"]

    def test_check_while_running_is_refused(self, setup, replies):
        chat, scanner, bot, gate = setup

        async def go():
            await chat.say("/check")
            await chat.say("/check")
            gate.set()
            while scanner.running:
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.05)

        run(go())
        assert "Scan started" in replies[0] and "already running" in replies[1]
        assert len(bot.sent) == 1

    def test_check_from_a_stranger_is_ignored(self, setup, replies):
        chat, scanner, bot, gate = setup
        run(chat.say("/check", user=OTHER))
        assert replies == [] and not scanner.running
        gate.set()

    def test_check_is_not_swallowed_by_the_catch_all(self, setup, replies):
        chat, scanner, bot, gate = setup
        run(chat.say("hello"))
        assert "/check" in replies[0] and not scanner.running
        gate.set()


class TestScheduledScans:
    def test_runs_immediately_when_never_run_then_waits(self, async_redis, keys):
        calls = []
        bot = RecordingBot()
        scanner = hhscanner.Scanner(bot, async_redis, keys, ADMIN, scan_fn=lambda: calls.append(1) or "ok",
                                clock=lambda: utc(8))

        async def go():
            task = asyncio.create_task(hhscanner.scheduled_scans(scanner, max_sleep=0.02))
            await asyncio.sleep(0.3)
            task.cancel()

        run(go())
        assert len(calls) == 1                                    # not again: next one is at 10:00
        assert bot.sent[0][1] == "Scheduled scan: ok"

    def test_runs_again_at_the_next_scheduled_time(self, async_redis, keys):
        calls = []
        now = [utc(8)]
        scanner = hhscanner.Scanner(RecordingBot(), async_redis, keys, ADMIN,
                                scan_fn=lambda: calls.append(1) or "ok", clock=lambda: now[0])

        async def go():
            task = asyncio.create_task(hhscanner.scheduled_scans(scanner, max_sleep=0.02))
            await asyncio.sleep(0.2)
            now[0] = utc(10)
            await asyncio.sleep(0.2)
            task.cancel()

        run(go())
        assert len(calls) == 2

    def test_recent_scan_delays_the_first_run(self, async_redis, keys):
        calls = []
        scanner = hhscanner.Scanner(RecordingBot(), async_redis, keys, ADMIN,
                                scan_fn=lambda: calls.append(1) or "ok", clock=lambda: utc(8))

        async def go():
            await async_redis.set(keys.last_scan, str(utc(7)))
            task = asyncio.create_task(hhscanner.scheduled_scans(scanner, max_sleep=0.02))
            await asyncio.sleep(0.2)
            task.cancel()

        run(go())
        assert calls == []

    def test_scheduler_survives_errors(self, async_redis, keys):
        scanner = hhscanner.Scanner(RecordingBot(), async_redis, keys, ADMIN, scan_fn=lambda: "ok")
        calls = []

        async def broken():
            calls.append(1)
            raise RuntimeError("redis down")

        scanner.seconds_until_due = broken

        async def go():
            task = asyncio.create_task(hhscanner.scheduled_scans(scanner, error_delay=0.01))
            await asyncio.sleep(0.1)
            task.cancel()

        run(go())
        assert len(calls) > 1


# --- CV matches: formatting, sending, and the scan -> match -> send run ---------------

def _match_factory():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from hh import db

    # One shared in-memory connection: send_matches reads the DB from a worker thread.
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    db.init_db(engine)
    return sessionmaker(engine, expire_on_commit=False)


def _add_match(factory, vacancy_id, matching=True, sent=False, **over):
    from hh import db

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
            text = messages.format_match(s.get(hhbot.db.Vacancy, 7))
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
            text = messages.format_match(s.get(hhbot.db.Vacancy, 7))
        assert "None" not in text and "\n\n\n" not in text
        assert "salary not specified" in text

    def test_letter_that_does_not_fit_is_dropped_whole(self):
        factory = _match_factory()
        _add_match(factory, 7)
        with factory() as s:
            v = s.get(hhbot.db.Vacancy, 7)
            assert "Cover letter" in messages.format_match(v, letter=("ру", "en"))
            text = messages.format_match(v, letter=("ру", "x" * messages.TELEGRAM_TEXT_LIMIT))
        assert "Cover letter" not in text and text.endswith(v.url)

    def test_is_cut_to_the_telegram_limit(self):
        factory = _match_factory()
        _add_match(factory, 7, title="T" * 5000)
        with factory() as s:
            assert len(messages.format_match(s.get(hhbot.db.Vacancy, 7))) <= messages.TELEGRAM_TEXT_LIMIT


class TestSendMatches:
    def test_sends_unsent_matches_and_marks_them(self):
        factory = _match_factory()
        _add_match(factory, 1)
        _add_match(factory, 2)
        bot = FakeBot()
        assert run(delivery.send_matches(bot, ADMIN, factory, pause=0)) == 2
        assert sorted(t.splitlines()[0] for _, t in bot.sent) == ["Job 1", "Job 2"]
        with factory() as s:
            assert all(v.sent_to_tg and v.sent_to_tg_at for v in s.query(hhbot.db.Vacancy))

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
            hhbot.db.upsert_vacancy(s, {"id": 1, "url": "u", "title": "x"})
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
            assert not any(v.sent_to_tg for v in s.query(hhbot.db.Vacancy))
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


class TestScannerWithMatching:
    def make(self, async_redis, keys, **kw):
        bot = RecordingBot()
        kw.setdefault("scan_fn", lambda: "2 new")
        return hhscanner.Scanner(bot, async_redis, keys, ADMIN, **kw), bot

    def test_founditgulf_is_searched_before_matching(self, async_redis, keys):
        order = []
        scanner, bot = self.make(
            async_redis, keys,
            scan_fn=lambda: order.append("hh") or "scanned",
            fg_scan_fn=lambda: order.append("fg") or "2 new",
            match_fn=lambda: order.append("match") or "",
        )
        asyncio.run(scanner.run("Scan"))
        assert order == ["hh", "fg", "match"]
        assert [text for _, text in bot.sent] == ["Scan: scanned", "Scan: 2 new"]

    def test_a_failed_founditgulf_search_is_reported_and_matching_still_runs(self, async_redis, keys):
        order = []

        def broken():
            raise RuntimeError("status 403")

        scanner, bot = self.make(async_redis, keys, scan_fn=lambda: "scanned", fg_scan_fn=broken,
                                 match_fn=lambda: order.append("match") or "")
        asyncio.run(scanner.run("Scan"))
        assert order == ["match"]
        assert "founditgulf scan failed: status 403" in [text for _, text in bot.sent]

    def test_scan_then_matching_then_sending_in_order(self, async_redis, keys):
        order = []

        async def send():
            order.append("send")

        scanner, bot = self.make(
            async_redis, keys,
            scan_fn=lambda: order.append("scan") or "2 new",
            match_fn=lambda: order.append("match") or "checked 2: 1 match",
            send_fn=send,
        )
        run(scanner.run("Scan"))
        assert order == ["scan", "match", "send"]
        assert [t for _, t in bot.sent] == ["Scan: 2 new", "CV matching: checked 2: 1 match"]
        assert scanner.running is False

    def test_no_message_when_matching_had_nothing_to_do(self, async_redis, keys):
        scanner, bot = self.make(async_redis, keys, match_fn=lambda: "")
        run(scanner.run("Scan"))
        assert [t for _, t in bot.sent] == ["Scan: 2 new"]

    def test_matching_failure_is_reported_and_matches_are_still_sent(self, async_redis, keys):
        sent = []

        def boom():
            raise RuntimeError("OPENAI_KEY is not set in .env")

        async def send():
            sent.append(1)

        scanner, bot = self.make(async_redis, keys, match_fn=boom, send_fn=send)
        run(scanner.run("Scan"))
        assert bot.sent[1][1] == "CV matching failed: OPENAI_KEY is not set in .env"
        assert sent == [1] and scanner.running is False

    def test_matching_still_runs_after_a_failed_scan(self, async_redis, keys):
        def boom():
            raise RuntimeError("login failed")

        calls = []
        scanner, bot = self.make(async_redis, keys, scan_fn=boom, match_fn=lambda: calls.append(1) or "")
        run(scanner.run("Scan"))
        assert calls == [1] and bot.sent[0][1] == "Scan failed: login failed"

    def test_send_failure_does_not_leave_the_scanner_busy(self, async_redis, keys):
        async def send():
            raise RuntimeError("db locked")

        scanner, _ = self.make(async_redis, keys, send_fn=send)
        run(scanner.run("Scan"))
        assert scanner.running is False

    def test_no_second_scan_while_matching_runs(self, async_redis, keys):
        import threading

        gate = threading.Event()
        scanner, _ = self.make(async_redis, keys, match_fn=lambda: gate.wait(5) and "done")

        async def go():
            assert scanner.spawn("Scan") is True
            for _ in range(50):  # let the scan finish and matching start
                await asyncio.sleep(0.01)
            assert scanner.running and scanner.spawn("Scan") is False
            gate.set()
            while scanner.running:
                await asyncio.sleep(0.01)

        run(go())

    def test_last_scan_is_recorded_before_matching(self, async_redis, keys):
        seen = []
        scanner, _ = self.make(async_redis, keys, match_fn=lambda: "")
        orig = scanner._match_and_send

        async def spy():
            seen.append(await async_redis.get(keys.last_scan))
            await orig()

        scanner._match_and_send = spy
        run(scanner.run("Scan"))
        assert seen[0] is not None


# --- /review: not-matching vacancies, newest to oldest ------------------------------

def _rejected_factory():
    """Vacancies 1..4 published on consecutive days (4 newest); 2 matches, 5 is not judged yet."""
    from hh import db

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
            text = messages.format_rejected(s.get(hhbot.db.Vacancy, 7))
        assert text.splitlines()[0] == "Job 7"
        assert "not matching, 88/100: Python and remote fit" in text
        assert text.endswith("https://hh.ru/vacancy/7")


class TestReview:
    def go(self, factory, async_redis, keys, bot=None, **kw):
        bot = bot or FakeBot()
        status = run(delivery.review_rejected(bot, async_redis, keys, ADMIN, factory, pause=0, **kw))
        return bot, status

    def test_pages_from_newest_to_oldest_without_repeats(self, async_redis, keys):
        factory = _rejected_factory()
        bot, status = self.go(factory, async_redis, keys, size=2)
        assert [t.splitlines()[0] for _, t in bot.sent] == ["Job 4", "Job 3"]
        assert status == "1 older not matching left. /review for more."
        bot, status = self.go(factory, async_redis, keys, size=2)
        assert [t.splitlines()[0] for _, t in bot.sent] == ["Job 1"]
        assert "last one" in status
        bot, status = self.go(factory, async_redis, keys, size=2)
        assert bot.sent == [] and "last one" in status

    def test_only_not_matching_vacancies_are_shown(self, async_redis, keys):
        bot, _ = self.go(_rejected_factory(), async_redis, keys)
        assert [t.splitlines()[0] for _, t in bot.sent] == ["Job 4", "Job 3", "Job 1"]  # not 2 (match), not 5 (pending)

    def test_restart_begins_from_the_newest(self, async_redis, keys):
        factory = _rejected_factory()
        self.go(factory, async_redis, keys, size=2)
        bot, _ = self.go(factory, async_redis, keys, size=2, restart=True)
        assert [t.splitlines()[0] for _, t in bot.sent] == ["Job 4", "Job 3"]

    def test_same_publication_time_is_still_paged_by_id(self, async_redis, keys):
        factory = _match_factory()
        for i in (1, 2, 3):
            _add_match(factory, i, matching=False)  # all published at the same moment
        seen = []
        for _ in range(3):
            bot, _ = self.go(factory, async_redis, keys, size=1)
            seen += [t.splitlines()[0] for _, t in bot.sent]
        assert seen == ["Job 3", "Job 2", "Job 1"]

    def test_nothing_rejected_yet(self, async_redis, keys):
        bot, status = self.go(_match_factory(), async_redis, keys)
        assert bot.sent == [] and status == "No rejected vacancies yet."

    def test_failed_send_keeps_the_cursor_on_the_last_delivered(self, async_redis, keys):
        factory = _rejected_factory()
        bot = FakeBot(fail_first=True)
        _, status = self.go(factory, async_redis, keys, bot=bot)
        assert bot.sent == [] and "Could not send" in status
        bot, _ = self.go(factory, async_redis, keys)
        assert [t.splitlines()[0] for _, t in bot.sent][0] == "Job 4"  # nothing was skipped

    def test_broken_cursor_starts_over(self, async_redis, keys):
        run(async_redis.set(keys.review_cursor, "garbage"))
        bot, _ = self.go(_rejected_factory(), async_redis, keys)
        assert bot.sent[0][1].startswith("Job 4")


class TestReviewCommand:
    def test_command_replies_with_status_and_reset_is_passed(self, dispatcher, async_redis, keys, replies, monkeypatch):
        calls = []

        async def fake_review(bot, r, k, admin_id, restart=False, **kw):
            calls.append(restart)
            return "status"

        monkeypatch.setattr(hhbot, "review_rejected", fake_review)
        chat = Chatter(dispatcher)
        run(chat.say("/review"))
        run(chat.say("/review reset"))
        assert calls == [False, True] and replies == ["status", "status"]

    def test_other_users_are_ignored(self, dispatcher, replies):
        run(Chatter(dispatcher).say("/review", user=OTHER))
        assert replies == []


# --- Telegram groups ------------------------------------------------------------------

def _add_post(factory, mid, matching=True, sent=False, **over):
    from hh import db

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
    from hh import db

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


class TestTgMatchJob:
    def test_the_bot_job_reports_both_steps_and_is_silent_without_work(self, monkeypatch):
        from hh.matcher import MatchResult, TgJobResult

        monkeypatch.setattr(hhbot.hhmatcher, "run_tg_job", lambda: TgJobResult(
            MatchResult(evaluated=4, matched=2), MatchResult(evaluated=2, matched=1)))
        text = hhbot._tg_match_job()
        assert text.splitlines()[0] == "sorted 4 new messages: 2 are vacancies."
        assert text.splitlines()[1].startswith("checked 2 vacancies against the CV: 1 match")
        monkeypatch.setattr(hhbot.hhmatcher, "run_tg_job", lambda: TgJobResult(MatchResult(), MatchResult()))
        assert hhbot._tg_match_job() == ""


class TestScannerWithTelegram:
    def make(self, async_redis, keys, **kw):
        bot = RecordingBot()
        kw.setdefault("scan_fn", lambda: "2 new")
        return hhscanner.Scanner(bot, async_redis, keys, ADMIN, **kw), bot

    def test_telegram_runs_after_hh_with_the_same_steps(self, async_redis, keys):
        order = []

        async def hh_send():
            order.append("hh send")

        async def tg_scan():
            order.append("tg scan")
            return "5 new"

        async def tg_send():
            order.append("tg send")

        scanner, bot = self.make(
            async_redis, keys,
            scan_fn=lambda: order.append("hh scan") or "2 new",
            match_fn=lambda: order.append("hh match") or "checked 2",
            send_fn=hh_send, tg_scan_fn=tg_scan,
            tg_match_fn=lambda: order.append("tg match") or "checked 5", tg_send_fn=tg_send,
        )
        run(scanner.run("Scan"))
        assert order == ["hh scan", "hh match", "hh send", "tg scan", "tg match", "tg send"]
        assert [t for _, t in bot.sent] == [
            "Scan: 2 new", "CV matching: checked 2", "Telegram: 5 new", "Telegram CV matching: checked 5"]
        assert scanner.running is False

    def test_nothing_changes_without_telegram_steps(self, async_redis, keys):
        scanner, bot = self.make(async_redis, keys)
        run(scanner.run("Scan"))
        assert [t for _, t in bot.sent] == ["Scan: 2 new"]

    def test_silent_when_there_is_nothing_to_report(self, async_redis, keys):
        async def tg_scan():
            return ""

        scanner, bot = self.make(async_redis, keys, tg_scan_fn=tg_scan, tg_match_fn=lambda: "")
        run(scanner.run("Scan"))
        assert [t for _, t in bot.sent] == ["Scan: 2 new"]

    def test_a_failed_hh_scan_does_not_skip_telegram(self, async_redis, keys):
        calls = []

        def boom():
            raise RuntimeError("hh down")

        async def tg_scan():
            calls.append("tg")
            return "1 new"

        scanner, bot = self.make(async_redis, keys, scan_fn=boom, tg_scan_fn=tg_scan)
        run(scanner.run("Scan"))
        assert calls == ["tg"] and [t for _, t in bot.sent] == ["Scan failed: hh down", "Telegram: 1 new"]

    def test_telegram_failures_are_reported_and_later_steps_still_run(self, async_redis, keys):
        sent = []

        async def tg_scan():
            raise RuntimeError("the Telegram account is not logged in")

        def tg_match():
            raise RuntimeError("OPENAI_KEY is not set in .env")

        async def tg_send():
            sent.append(1)

        scanner, bot = self.make(async_redis, keys, tg_scan_fn=tg_scan, tg_match_fn=tg_match, tg_send_fn=tg_send)
        run(scanner.run("Scan"))
        assert [t for _, t in bot.sent][1:] == [
            "Telegram scan failed: the Telegram account is not logged in",
            "Telegram CV matching failed: OPENAI_KEY is not set in .env"]
        assert sent == [1] and scanner.running is False

    def test_a_telegram_send_failure_does_not_leave_the_scanner_busy(self, async_redis, keys):
        async def tg_send():
            raise RuntimeError("telegram down")

        scanner, bot = self.make(async_redis, keys, tg_send_fn=tg_send)
        run(scanner.run("Scan"))
        assert scanner.running is False

    def test_no_second_scan_while_the_telegram_part_runs(self, async_redis, keys):
        async def go():
            gate = asyncio.Event()

            async def tg_scan():
                await gate.wait()
                return ""

            scanner, _ = self.make(async_redis, keys, tg_scan_fn=tg_scan)
            assert scanner.spawn("Scan") is True
            await asyncio.sleep(0.05)
            assert scanner.running is True and scanner.spawn("Scan") is False
            gate.set()
            await asyncio.sleep(0.05)
            assert scanner.running is False

        run(go())


class FakeTg:
    """Stands in for hh.tg.TgSource in the group commands."""

    def __init__(self, found=(), error=None):
        self.found, self.error, self.queries = list(found), error, []

    async def dialogs(self):
        if self.error:
            raise self.error
        return self.found

    async def add_group(self, query):
        self.queries.append(query)
        if self.error:
            raise self.error
        return (self.found[0] if len(self.found) == 1 else None), self.found


class TestGroupCommands:
    def make(self, async_redis, keys, tg=None):
        factory = _match_factory()
        dp = Dispatcher()
        dp.include_router(hhbot.build_router(async_redis, keys, ADMIN, tg=tg, session_factory=factory))
        return Chatter(dp), factory

    def info(self, chat_id=-1001, title="Python Jobs", username=None):
        from hh.tg import GroupInfo

        return GroupInfo(chat_id, title, username)

    def test_groups_lists_stored_groups(self, async_redis, keys, replies):
        from hh import db

        chat, factory = self.make(async_redis, keys)
        run(chat.say("/groups"))
        assert "No Telegram groups" in replies[0] and "/addgroup" in replies[0]
        with factory() as s:
            g, _ = db.upsert_tg_group(s, -1001, "Python Jobs")
            g.last_scanned_at = datetime.datetime(2026, 12, 17, 9, 30)
            db.upsert_tg_group(s, -1002, "Remote")
            s.commit()
        run(chat.say("/groups"))
        assert "Python Jobs\n  id -1001, last read 2026-12-17 09:30 UTC" in replies[1]
        assert "Remote\n  id -1002, not read yet" in replies[1]

    def test_addgroup_stores_the_single_match(self, async_redis, keys, replies):
        tg = FakeTg([self.info()])
        chat, factory = self.make(async_redis, keys, tg)
        run(chat.say("/addgroup python jobs"))
        assert tg.queries == ["python jobs"] and "Added: Python Jobs (-1001)" in replies[0]

    def test_addgroup_of_a_bot_chat_says_it_is_never_marked_read(self, async_redis, keys, replies):
        from hh.tg import GroupInfo

        chat, _ = self.make(async_redis, keys, FakeTg([GroupInfo(1185216597, "getmatch: бот с IT-вакансиями", None, is_bot=True)]))
        run(chat.say("/addgroup getmatch"))
        assert "Added: getmatch: бот с IT-вакансиями (1185216597)" in replies[0] and "never marked as read" in replies[0]

    def test_addgroup_with_several_matches_asks_for_the_id(self, async_redis, keys, replies):
        tg = FakeTg([self.info(-1001, "Jobs A"), self.info(-1002, "Jobs B", "jobsb")])
        chat, _ = self.make(async_redis, keys, tg)
        run(chat.say("/addgroup jobs"))
        assert "2 match" in replies[0] and "Jobs A: -1001" in replies[0] and "Jobs B: -1002 (@jobsb)" in replies[0]

    def test_addgroup_without_a_match(self, async_redis, keys, replies):
        chat, _ = self.make(async_redis, keys, FakeTg())
        run(chat.say("/addgroup nothing"))
        assert "No group or channel" in replies[0]

    def test_addgroup_alone_lists_the_accounts_groups(self, async_redis, keys, replies):
        chat, _ = self.make(async_redis, keys, FakeTg([self.info()]))
        run(chat.say("/addgroup"))
        assert "Python Jobs: -1001" in replies[0]
        chat, _ = self.make(async_redis, keys, FakeTg())
        run(chat.say("/addgroup"))
        assert "no groups" in replies[1]

    def test_addgroup_errors_are_shown(self, async_redis, keys, replies):
        chat, _ = self.make(async_redis, keys, FakeTg(error=RuntimeError("not logged in")))
        run(chat.say("/addgroup jobs"))
        assert replies[0] == "Could not look that up: not logged in"

    def test_addgroup_without_telegram_set_up(self, async_redis, keys, replies):
        chat, _ = self.make(async_redis, keys, None)
        run(chat.say("/addgroup jobs"))
        assert "TG_API_ID" in replies[0] and "tg-login" in replies[0]

    def test_delgroup_disables(self, async_redis, keys, replies):
        from hh import db

        chat, factory = self.make(async_redis, keys)
        with factory() as s:
            db.upsert_tg_group(s, -1001, "Python Jobs")
            s.commit()
        run(chat.say("/delgroup -1001"))
        run(chat.say("/delgroup -5"))
        run(chat.say("/delgroup"))
        run(chat.say("/delgroup jobs"))
        assert replies[0].startswith("Disabled") and "even if it is in your Telegram folder" in replies[0]
        assert replies[1].startswith("No such group")
        assert replies[2].startswith("Usage") and replies[3].startswith("Usage")
        with factory() as s:        # the row stays, so a folder sync does not bring the group back
            assert [(g.chat_id, g.enabled) for g in db.tg_groups(s)] == [(-1001, False)]
            assert db.tg_groups(s, enabled_only=True) == []

    def test_strangers_are_ignored(self, async_redis, keys, replies):
        chat, _ = self.make(async_redis, keys, FakeTg([self.info()]))
        for command in ("/groups", "/addgroup x", "/delgroup 1"):
            run(chat.say(command, user=OTHER))
        assert replies == []
