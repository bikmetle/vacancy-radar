import json
import os
import stat

import pytest
import requests

from hh import auth


class Resp:
    def __init__(self, data=None, status=200):
        self.data, self.status_code = data, status

    def json(self):
        if self.data is None:
            raise ValueError("not json")
        return self.data


@pytest.fixture
def session():
    s = requests.Session()
    s.cookies.set("_xsrf", "tok123", domain="hh.ru")
    return s


@pytest.fixture
def post(monkeypatch, session):
    """Capture session.post calls; set post.reply to the response to return."""
    calls = []

    def fake_post(url, files=None, headers=None, timeout=None):
        calls.append({"url": url, "fields": {k: v[1] for k, v in files.items()}, "headers": headers})
        return fake_post.reply

    fake_post.reply = Resp({"success": True})
    fake_post.calls = calls
    monkeypatch.setattr(session, "post", fake_post)
    return fake_post


class TestSavedCredentials:
    def test_round_trip_and_private_permissions(self, tmp_path):
        cookies = [{"name": "hhtoken", "value": "x"}]
        headers = [{"name": "User-Agent", "value": "ua"}]
        auth.save_auth(cookies, headers, tmp_path / "nested")
        assert auth.load_auth(tmp_path / "nested") == (cookies, headers)
        for name in ("cookies.json", "headers.json"):
            mode = stat.S_IMODE(os.stat(tmp_path / "nested" / name).st_mode)
            assert mode == 0o600

    def test_load_missing_raises_login_error(self, tmp_path):
        with pytest.raises(auth.LoginError, match="python -m hh login"):
            auth.load_auth(tmp_path)


class TestPostForm:
    def test_sends_multipart_with_xsrf_and_xhr_headers(self, session, post):
        auth._post_form(session, "https://hh.ru/x", {"a": "1"})
        call = post.calls[0]
        assert call["fields"] == {"a": "1"}
        assert call["headers"]["X-Xsrftoken"] == "tok123"
        assert call["headers"]["X-Requested-With"] == "XMLHttpRequest"

    def test_missing_xsrf_cookie(self):
        with pytest.raises(auth.LoginError, match="_xsrf"):
            auth._post_form(requests.Session(), "https://hh.ru/x", {})

    def test_non_json_body(self, session, post):
        post.reply = Resp(None, status=403)
        with pytest.raises(auth.LoginError, match="403"):
            auth._post_form(session, "https://hh.ru/x", {})


class TestRequestCode:
    def test_sends_expected_fields(self, session, post):
        post.reply = Resp({"success": True, "key": "CODE_SEND_OK"})
        auth.request_code(session, "me@example.com")
        call = post.calls[0]
        assert call["url"] == auth.OTP_GENERATE_URL
        assert call["fields"]["login"] == "me@example.com"
        assert call["fields"]["otpType"] == "email"
        assert call["fields"]["operationType"] == "applicant_otp_auth"

    def test_captcha_is_login_error(self, session, post):
        post.reply = Resp({"success": False, "hhcaptcha": {"isBot": True}})
        with pytest.raises(auth.LoginError, match="captcha"):
            auth.request_code(session, "me@example.com")

    def test_failure_is_login_error(self, session, post):
        post.reply = Resp({"success": False, "key": "TOO_OFTEN"})
        with pytest.raises(auth.LoginError, match="TOO_OFTEN"):
            auth.request_code(session, "me@example.com")


class TestSubmitCode:
    def test_sends_email_and_code(self, session, post):
        auth.submit_code(session, "me@example.com", "1234")
        call = post.calls[0]
        assert call["url"] == auth.LOGIN_BY_CODE_URL
        assert (call["fields"]["username"], call["fields"]["code"]) == ("me@example.com", "1234")

    def test_rejected_code_is_retryable(self, session, post):
        post.reply = Resp({"success": False, "verification": {"key": "WRONG_CODE"}})
        with pytest.raises(auth.CodeRejectedError, match="WRONG_CODE"):
            auth.submit_code(session, "me@example.com", "0000")

    def test_captcha_is_not_retryable(self, session, post):
        post.reply = Resp({"success": False, "recaptcha": {"isBot": True}})
        with pytest.raises(auth.LoginError) as exc:
            auth.submit_code(session, "me@example.com", "0000")
        assert not isinstance(exc.value, auth.CodeRejectedError)


class FakeCookie:
    def __init__(self, name, domain=".hh.ru"):
        self.name, self.value, self.domain, self.path = name, "v", domain, "/"


class FakeLoginSession:
    def __init__(self):
        self.headers, self.cookies = {}, []

    def get(self, url, timeout=None):
        return Resp(status=200)


@pytest.fixture
def fake_hh(monkeypatch, tmp_path):
    """Replace the network layer of login(). `state.accept` is the one good code."""
    state = type("S", (), {"accept": "3333", "submitted": [], "requested": 0, "submit_error": None})()
    monkeypatch.setattr(auth.requests, "Session", FakeLoginSession)

    def request_code(session, email):
        state.requested += 1

    def submit_code(session, email, code):
        state.submitted.append(code)
        if state.submit_error:
            raise state.submit_error
        if code != state.accept:
            raise auth.CodeRejectedError("code rejected: WRONG_CODE")
        session.cookies.extend([FakeCookie("hhtoken"), FakeCookie("other", domain="example.com")])

    monkeypatch.setattr(auth, "request_code", request_code)
    monkeypatch.setattr(auth, "submit_code", submit_code)
    state.dir = tmp_path
    return state


def code_source(codes):
    """A get_code() that returns `codes` in order and records its arguments."""
    it = iter(codes)
    calls = []

    def get_code(attempt, max_attempts, error):
        calls.append((attempt, max_attempts, error))
        return next(it)

    get_code.calls = calls
    return get_code


class TestLogin:
    def test_success_saves_only_hh_cookies(self, fake_hh):
        notes = []
        cookies, headers = auth.login(
            "me@example.com", fake_hh.dir, get_code=code_source(["3333"]), notify=notes.append
        )
        assert [c["name"] for c in cookies] == ["hhtoken"]            # example.com cookie dropped
        assert {"name": "User-Agent", "value": auth.BROWSER_HEADERS["User-Agent"]} in headers
        assert auth.load_auth(fake_hh.dir) == (cookies, headers)
        assert notes == ["hh.ru login succeeded."]
        assert fake_hh.requested == 1

    def test_retries_rejected_code_with_a_new_one(self, fake_hh):
        get_code = code_source([" 1111 ", "2222", "3333"])
        auth.login("me@example.com", fake_hh.dir, get_code=get_code)
        assert fake_hh.submitted == ["1111", "2222", "3333"]          # stripped
        assert get_code.calls[0] == (1, 5, None)
        assert get_code.calls[1] == (2, 5, "code rejected: WRONG_CODE")
        assert fake_hh.requested == 1                                  # no new email per retry

    def test_gives_up_after_max_attempts(self, fake_hh):
        notes = []
        get_code = code_source(["0000"] * 10)
        with pytest.raises(auth.LoginError, match="giving up after 5 attempts"):
            auth.login("me@example.com", fake_hh.dir, get_code=get_code, notify=notes.append)
        assert len(fake_hh.submitted) == 5
        assert len(notes) == 1 and "giving up after 5 attempts" in notes[0]
        assert not (fake_hh.dir / "cookies.json").exists()

    def test_max_attempts_is_configurable(self, fake_hh):
        with pytest.raises(auth.LoginError):
            auth.login("me@example.com", fake_hh.dir, get_code=code_source(["0"] * 9), max_attempts=2)
        assert len(fake_hh.submitted) == 2

    def test_non_rejection_error_is_not_retried(self, fake_hh):
        fake_hh.submit_error = auth.LoginError("captcha")
        notes = []
        with pytest.raises(auth.LoginError, match="captcha"):
            auth.login("me@example.com", fake_hh.dir, get_code=code_source(["1", "2"]), notify=notes.append)
        assert len(fake_hh.submitted) == 1
        assert notes == ["hh.ru login failed: captcha"]

    def test_no_hhtoken_cookie_fails(self, fake_hh, monkeypatch):
        monkeypatch.setattr(auth, "submit_code", lambda *a: None)
        with pytest.raises(auth.LoginError, match="hhtoken"):
            auth.login("me@example.com", fake_hh.dir, get_code=code_source(["3333"]))

    def test_email_from_env(self, fake_hh, monkeypatch):
        monkeypatch.setenv("HH_EMAIL", " env@example.com ")
        seen = []
        monkeypatch.setattr(auth, "request_code", lambda s, email: seen.append(email))
        auth.login(auth_dir=fake_hh.dir, get_code=code_source(["3333"]))
        assert seen == ["env@example.com"]

    def test_missing_email(self, fake_hh):
        with pytest.raises(auth.LoginError, match="HH_EMAIL"):
            auth.login(auth_dir=fake_hh.dir, get_code=code_source([]))

    def test_login_page_http_error(self, fake_hh, monkeypatch):
        monkeypatch.setattr(FakeLoginSession, "get", lambda self, url, timeout=None: Resp(status=503))
        with pytest.raises(auth.LoginError, match="503"):
            auth.login("me@example.com", fake_hh.dir, get_code=code_source([]))


class TestLoginFromEnv:
    @pytest.fixture
    def calls(self, monkeypatch):
        calls = []
        monkeypatch.setattr(auth, "login", lambda *a, **k: calls.append((a, k)) or ([], []))
        return calls

    def test_terminal_when_redis_not_configured(self, calls):
        auth.login_from_env("me@example.com")
        assert calls == [(("me@example.com", auth.DEFAULT_AUTH_DIR), {})]

    def test_terminal_flag_overrides_redis(self, calls, monkeypatch):
        monkeypatch.setenv("REDIS_URL", "redis://x")
        auth.login_from_env("me@example.com", terminal=True)
        assert "get_code" not in calls[0][1]

    def test_telegram_flag_forces_telegram_without_redis_url(self, calls, monkeypatch):
        from hh import bridge

        class StubBridge:
            def code_getter(self, email):
                return "getter"

            def send(self, text):
                pass

        monkeypatch.setattr(bridge, "TelegramBridge", StubBridge)
        auth.login_from_env("me@example.com", telegram=True)   # REDIS_URL is not set
        assert calls[0][1]["get_code"] == "getter"

    def test_telegram_when_redis_configured(self, calls, monkeypatch):
        from hh import bridge

        class StubBridge:
            def code_getter(self, email):
                return f"getter-for-{email}"

            def send(self, text):
                pass

        monkeypatch.setenv("REDIS_URL", "redis://x")
        monkeypatch.setattr(bridge, "TelegramBridge", StubBridge)
        auth.login_from_env("me@example.com")
        kwargs = calls[0][1]
        assert kwargs["get_code"] == "getter-for-me@example.com"
        assert callable(kwargs["notify"])
