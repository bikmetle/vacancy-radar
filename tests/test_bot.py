import asyncio
import datetime
import json

import pytest
from aiogram import Bot, Dispatcher
from aiogram.types import Chat, Message, Update, User

from hh import bot as hhbot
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


class TestScanner:
    def make(self, async_redis, keys, scan_fn, interval=3600):
        bot = RecordingBot()
        return hhbot.Scanner(bot, async_redis, keys, ADMIN, scan_fn=scan_fn, interval=interval), bot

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
        import time

        scanner, _ = self.make(async_redis, keys, lambda: "x", interval=100)

        async def go():
            assert await scanner.seconds_until_due() == 0           # never ran
            await async_redis.set(keys.last_scan, str(time.time() - 30))
            assert 60 < await scanner.seconds_until_due() <= 70
            await async_redis.set(keys.last_scan, str(time.time() - 500))
            assert await scanner.seconds_until_due() == 0

        run(go())


class TestCheckCommand:
    @pytest.fixture
    def setup(self, async_redis, keys, replies):
        import threading

        gate = threading.Event()
        bot = RecordingBot()
        scanner = hhbot.Scanner(bot, async_redis, keys, ADMIN, scan_fn=lambda: gate.wait(5) and "2 new")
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
        scanner = hhbot.Scanner(bot, async_redis, keys, ADMIN, scan_fn=lambda: calls.append(1) or "ok", interval=3600)

        async def go():
            task = asyncio.create_task(hhbot.scheduled_scans(scanner, max_sleep=0.02))
            await asyncio.sleep(0.3)
            task.cancel()

        run(go())
        assert len(calls) == 1                                    # not again: next one is 1 h away
        assert bot.sent[0][1] == "Scheduled scan: ok"

    def test_runs_again_once_the_interval_has_passed(self, async_redis, keys):
        calls = []
        scanner = hhbot.Scanner(RecordingBot(), async_redis, keys, ADMIN,
                                scan_fn=lambda: calls.append(1) or "ok", interval=0.2)

        async def go():
            task = asyncio.create_task(hhbot.scheduled_scans(scanner, max_sleep=0.02))
            await asyncio.sleep(0.7)
            task.cancel()

        run(go())
        assert 2 <= len(calls) <= 4

    def test_recent_scan_delays_the_first_run(self, async_redis, keys):
        import time

        calls = []
        scanner = hhbot.Scanner(RecordingBot(), async_redis, keys, ADMIN,
                                scan_fn=lambda: calls.append(1) or "ok", interval=3600)

        async def go():
            await async_redis.set(keys.last_scan, str(time.time() - 60))
            task = asyncio.create_task(hhbot.scheduled_scans(scanner, max_sleep=0.02))
            await asyncio.sleep(0.2)
            task.cancel()

        run(go())
        assert calls == []

    def test_scheduler_survives_errors(self, async_redis, keys):
        scanner = hhbot.Scanner(RecordingBot(), async_redis, keys, ADMIN, scan_fn=lambda: "ok")
        calls = []

        async def broken():
            calls.append(1)
            raise RuntimeError("redis down")

        scanner.seconds_until_due = broken

        async def go():
            task = asyncio.create_task(hhbot.scheduled_scans(scanner, error_delay=0.01))
            await asyncio.sleep(0.1)
            task.cancel()

        run(go())
        assert len(calls) > 1
