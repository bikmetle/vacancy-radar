"""The Bot API client: sending, and waiting for the hh.ru login code."""
import asyncio

import pytest
import requests

from hh import auth, botapi
from hh.config import ConfigError

ADMIN = 4242


class Response:
    def __init__(self, data):
        self.data = data

    def json(self):
        return self.data


def ok(result):
    return {"ok": True, "result": result}


def reply(update_id, text, to=100, user=ADMIN):
    return {"update_id": update_id, "message": {"from": {"id": user}, "text": text,
                                                "reply_to_message": {"message_id": to}}}


class Telegram:
    """Answers sendMessage with ids from 100 on, getUpdates with the queued batches."""

    def __init__(self, batches=()):
        self.batches, self.calls, self.next_id = list(batches), [], 100

    def post(self, url, json, timeout):
        method = url.rsplit("/", 1)[1]
        self.calls.append((method, json))
        if method == "getUpdates":
            return Response(ok(self.batches.pop(0) if self.batches else []))
        self.next_id += 1
        return Response(ok({"message_id": self.next_id - 1}))

    def texts(self):
        return [p["text"] for m, p in self.calls if m == "sendMessage"]


def api(session, **kwargs):
    return botapi.BotAPI("1:SECRET", ADMIN, session=session, **kwargs)


@pytest.mark.parametrize("env,missing", [
    ({"TG_ADMIN_ID": "1"}, "TG_BOT_TOKEN"), ({"TG_BOT_TOKEN": "t"}, "TG_ADMIN_ID"),
    ({"TG_BOT_TOKEN": "t", "TG_ADMIN_ID": "abc"}, "TG_ADMIN_ID"),
])
def test_missing_settings(monkeypatch, env, missing):
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    with pytest.raises(ConfigError, match=missing):
        botapi.BotAPI.from_env()


def test_send_message_goes_to_the_chat():
    session = Telegram()
    asyncio.run(api(session).send_message(ADMIN, "hi"))
    assert session.calls == [("sendMessage", {"chat_id": ADMIN, "text": "hi"})]


def test_a_refusal_and_a_network_error_never_show_the_token():
    class Refusing:
        def post(self, url, json, timeout):
            return Response({"ok": False, "description": "chat not found"})

    class Broken:
        def post(self, url, json, timeout):
            raise requests.ConnectionError(f"cannot reach {url}")

    with pytest.raises(botapi.TelegramError, match="chat not found"):
        api(Refusing()).send("hi")
    with pytest.raises(botapi.TelegramError) as error:
        api(Broken(), sleep=lambda s: None).send("hi")
    assert "SECRET" not in str(error.value) and error.value.__suppress_context__
    api(Broken(), sleep=lambda s: None).notify("hi")  # does not raise


def test_a_dropped_connection_is_tried_again():
    class Flaky(Telegram):
        failures = 2

        def post(self, url, json, timeout):
            if self.failures:
                self.failures -= 1
                raise requests.ConnectionError("reset")
            return super().post(url, json, timeout)

    slept = []
    assert api(Flaky(), sleep=slept.append).send("hi") == 100 and slept == [2, 10]


def test_slow_down_is_waited_out_once():
    answers = [{"ok": False, "parameters": {"retry_after": 3}}, ok({"message_id": 7})]
    slept = []

    class Busy:
        def post(self, url, json, timeout):
            return Response(answers.pop(0))

    assert api(Busy(), sleep=slept.append).send("hi") == 7 and slept == [3]


def test_code_is_the_admins_reply_to_the_request():
    session = Telegram([
        [reply(1, "1111", user=999), reply(2, "2222", to=55)],  # a stranger; an older request
        [reply(3, "what?")],
        [reply(4, " 4321 ")],
    ])
    get_code = api(session).code_getter("me@example.com", timeout=60)
    assert get_code(1, 5, None) == "4321"
    assert "me@example.com" in session.texts()[0] and "4-8 digits" in session.texts()[1]
    assert [p.get("offset") for m, p in session.calls if m == "getUpdates"] == [None, 3, 4]


def test_retry_request_names_the_reason():
    session = Telegram([[reply(1, "4321")]])
    api(session).code_getter("me@example.com", timeout=60)(3, 5, "code rejected: WRONG_CODE")
    text = session.texts()[0]
    assert "attempt 2/5" in text and "WRONG_CODE" in text and "attempt 3/5" in text


def test_no_reply_in_time_is_a_login_error():
    with pytest.raises(auth.LoginError, match="no code received"):
        api(Telegram()).code_getter("me@example.com", timeout=0)(1, 5, None)
