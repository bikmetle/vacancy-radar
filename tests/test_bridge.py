import json
import threading
import time

import pytest

from hh import auth, bridge


class TestKeys:
    def test_prefix_from_env(self, monkeypatch):
        monkeypatch.setenv("HH_REDIS_PREFIX", "proj")
        assert bridge.Keys().outbox == "proj:tg:outbox"

    def test_default_prefix(self):
        k = bridge.Keys()
        assert k.codes == "hh:login:codes" and k.code_msg(5) == "hh:tg:code_msg:5"


def test_is_configured(monkeypatch):
    assert bridge.is_configured() is False
    monkeypatch.setenv("REDIS_URL", "redis://x")
    assert bridge.is_configured() is True


@pytest.mark.parametrize("text,ok", [
    ("1234", True), ("12345678", True), ("123", False), ("123456789", False),
    ("12a4", False), ("", False), ("12 34", False),
])
def test_code_regex(text, ok):
    assert bool(bridge.CODE_RE.match(text)) is ok


def test_send_queues_json(tg, sync_redis, keys):
    tg.send("привет", expects_code=True)
    tg.send("second")
    # producers LPUSH, the bot RPOPs: first sent is first out
    assert json.loads(sync_redis.rpop(keys.outbox)) == {"text": "привет", "expects_code": True}
    assert json.loads(sync_redis.rpop(keys.outbox)) == {"text": "second", "expects_code": False}


def wait_until(pred, timeout=3):
    end = time.monotonic() + timeout
    while not pred():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.01)


class TestAskCode:
    def test_returns_code_pushed_by_admin(self, tg, sync_redis, keys):
        result = {}
        t = threading.Thread(target=lambda: result.update(code=tg.ask_code("enter code")))
        t.start()
        wait_until(lambda: sync_redis.exists(keys.waiting))
        sync_redis.rpush(keys.codes, " 4321 ")
        t.join(3)
        assert result["code"] == "4321"
        assert not sync_redis.exists(keys.waiting)                    # cleaned up
        assert json.loads(sync_redis.rpop(keys.outbox))["expects_code"] is True

    def test_stale_code_is_discarded(self, tg, sync_redis, keys):
        sync_redis.rpush(keys.codes, "0000")                          # left over from an old run
        result = {}
        t = threading.Thread(target=lambda: result.update(code=tg.ask_code("enter code")))
        t.start()
        wait_until(lambda: sync_redis.exists(keys.waiting))
        sync_redis.rpush(keys.codes, "1111")
        t.join(3)
        assert result["code"] == "1111"

    def test_timeout(self, sync_redis, keys):
        short = bridge.TelegramBridge(timeout=0, prefix="test", client=sync_redis)
        with pytest.raises(bridge.CodeTimeout):
            short.ask_code("enter code")
        assert not sync_redis.exists(keys.waiting)


class TestCodeGetter:
    def ask_text(self, tg, sync_redis, keys, *args):
        """Run get_code in a thread, answer it, and return the message it queued."""
        get_code = tg.code_getter("me@example.com")
        t = threading.Thread(target=lambda: get_code(*args))
        t.start()
        wait_until(lambda: sync_redis.exists(keys.waiting))
        sync_redis.rpush(keys.codes, "1234")
        t.join(3)
        return json.loads(sync_redis.rpop(keys.outbox))["text"]

    def test_first_request_mentions_email_and_reply(self, tg, sync_redis, keys):
        text = self.ask_text(tg, sync_redis, keys, 1, 5, None)
        assert "me@example.com" in text and "Reply to this message" in text

    def test_retry_request_has_reason_and_attempt_counts(self, tg, sync_redis, keys):
        text = self.ask_text(tg, sync_redis, keys, 3, 5, "code rejected: WRONG_CODE")
        assert "attempt 2/5" in text and "WRONG_CODE" in text and "attempt 3/5" in text

    def test_timeout_becomes_login_error(self, sync_redis):
        short = bridge.TelegramBridge(timeout=0, prefix="test", client=sync_redis)
        with pytest.raises(auth.LoginError, match="no code received"):
            short.code_getter("me@example.com")(1, 5, None)
