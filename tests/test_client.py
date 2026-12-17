import pytest

from hh import HH, VacancyIdsNotFoundError, client
from hh.auth import save_auth
from tests.test_parsing import card, vacancy_html


class Resp:
    def __init__(self, text="", status=200):
        self.text, self.status_code = text, status


@pytest.fixture
def hh():
    return HH(
        [{"name": "hhtoken", "value": "t"}],
        [{"name": "User-Agent", "value": "ua"}, {"name": "Cookie", "value": "x=1"},
         {"name": "Accept-Encoding", "value": "br"}, {"name": "Accept", "value": "text/html"}],
    )


def stub_get(hh, monkeypatch, response):
    calls = []

    def get(url, params=None, headers=None, timeout=None):
        calls.append({"url": url, "params": params, "headers": headers})
        return response

    monkeypatch.setattr(hh.session, "get", get)
    return calls


class TestConstruction:
    def test_cookies_loaded_and_unreplayable_headers_dropped(self, hh):
        assert hh.cookies == {"hhtoken": "t"}
        assert hh.headers == {"User-Agent": "ua", "Accept": "text/html"}
        assert hh.session.cookies.get("hhtoken") == "t"


class TestIsAuthenticated:
    def test_200_is_true(self, hh, monkeypatch):
        calls = stub_get(hh, monkeypatch, Resp(status=200))
        assert hh.is_authenticated() is True
        assert calls[0]["url"] == "https://chatik.hh.ru/chatik/api/chats"
        assert calls[0]["params"] == {
            "filterUnread": "false",
            "filterHasTextMessage": "false",
            "reason": "action",
            "do_not_track_session_events": "true",
        }
        assert calls[0]["headers"]["Accept"] == "application/json"

    @pytest.mark.parametrize("status", [301, 401, 403, 500])
    def test_other_statuses_are_false(self, hh, monkeypatch, status):
        stub_get(hh, monkeypatch, Resp(status=status))
        assert hh.is_authenticated() is False


class TestFromAuthDir:
    @pytest.fixture
    def logins(self, monkeypatch):
        logins = []

        def fake_login(auth_dir, telegram=None):
            logins.append(auth_dir)
            return [{"name": "hhtoken", "value": "fresh"}], []

        monkeypatch.setattr(client, "login_from_env", fake_login)
        return logins

    def test_missing_credentials_trigger_login(self, tmp_path, logins):
        hh = HH.from_auth_dir(tmp_path)
        assert logins == [tmp_path]
        assert hh.cookies == {"hhtoken": "fresh"}

    def test_expired_credentials_trigger_login(self, tmp_path, logins, monkeypatch):
        save_auth([{"name": "hhtoken", "value": "old"}], [], tmp_path)
        monkeypatch.setattr(HH, "is_authenticated", lambda self: False)
        hh = HH.from_auth_dir(tmp_path)
        assert logins == [tmp_path]
        assert hh.cookies == {"hhtoken": "fresh"}

    def test_telegram_flag_is_passed_to_login(self, tmp_path, monkeypatch):
        seen = []
        monkeypatch.setattr(
            client, "login_from_env", lambda auth_dir, telegram=None: seen.append(telegram) or ([], [])
        )
        HH.from_auth_dir(tmp_path, telegram=True)
        assert seen == [True]

    def test_valid_credentials_do_not_login(self, tmp_path, logins, monkeypatch):
        save_auth([{"name": "hhtoken", "value": "good"}], [], tmp_path)
        monkeypatch.setattr(HH, "is_authenticated", lambda self: True)
        hh = HH.from_auth_dir(tmp_path)
        assert logins == []
        assert hh.cookies == {"hhtoken": "good"}


class TestSearch:
    def test_returns_ids_and_merges_search_params(self, hh, monkeypatch):
        calls = stub_get(hh, monkeypatch, Resp(card(1) + card(2)))
        assert hh.get_vacancy_ids(page=3, text="django") == ["1", "2"]
        params = calls[0]["params"]
        assert params["text"] == "django" and params["page"] == 3
        assert params["work_format"] == client.DEFAULT_SEARCH["work_format"]

    def test_first_page_has_no_page_param(self, hh, monkeypatch):
        calls = stub_get(hh, monkeypatch, Resp(card(1)))
        hh.get_vacancy_ids()
        assert "page" not in calls[0]["params"]

    def test_empty_results_raise(self, hh, monkeypatch):
        stub_get(hh, monkeypatch, Resp("<html></html>"))
        with pytest.raises(VacancyIdsNotFoundError):
            hh.get_vacancy_ids(page=9)


class TestVacancy:
    def test_get_vacancy(self, hh, monkeypatch):
        calls = stub_get(hh, monkeypatch, Resp(vacancy_html()))
        v = hh.get_vacancy(42)
        assert calls[0]["url"] == "https://hh.ru/vacancy/42"
        assert v["id"] == 42 and v["title"] == "Backend dev"

    def test_description_wrapper(self, hh, monkeypatch):
        stub_get(hh, monkeypatch, Resp(vacancy_html()))
        assert "Python" in hh.get_vacancy_description(42)

    def test_description_empty_when_page_has_no_posting(self, hh, monkeypatch):
        stub_get(hh, monkeypatch, Resp("<html>blocked</html>"))
        assert hh.get_vacancy(42) is None
        assert hh.get_vacancy_description(42) == ""
