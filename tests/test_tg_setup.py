import pytest

from hh import tg_setup


def test_replaces_existing_lines_and_keeps_the_rest(tmp_path):
    env = tmp_path / ".env"
    env.write_text("A=1\nTG_API_ID=\n  TG_API_HASH = old\nB=2\n")
    tg_setup.set_env_values(env, {"TG_API_ID": "123", "TG_API_HASH": "abc"})
    assert env.read_text() == "A=1\nTG_API_ID=123\nTG_API_HASH=abc\nB=2\n"


def test_appends_missing_keys_and_creates_the_file(tmp_path):
    env = tmp_path / ".env"
    tg_setup.set_env_values(env, {"TG_API_ID": "1"})
    assert env.read_text() == "TG_API_ID=1\n"
    tg_setup.set_env_values(env, {"TG_API_HASH": "x"})
    assert env.read_text() == "TG_API_ID=1\nTG_API_HASH=x\n"


def test_a_key_that_only_starts_the_same_is_not_replaced(tmp_path):
    env = tmp_path / ".env"
    env.write_text("TG_API_ID_OLD=9\n")
    tg_setup.set_env_values(env, {"TG_API_ID": "1"})
    assert env.read_text() == "TG_API_ID_OLD=9\nTG_API_ID=1\n"


def test_ask_retries_until_valid_and_enter_keeps_current(monkeypatch):
    answers = iter(["abc", "", "42"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    assert tg_setup.ask("id", valid=str.isdigit) == "42"
    monkeypatch.setattr("builtins.input", lambda prompt: "")
    assert tg_setup.ask("id", current="7", valid=str.isdigit) == "7"


def test_api_hash_format():
    assert tg_setup.API_HASH_RE.fullmatch("0123456789abcdef0123456789abcdef")
    assert not tg_setup.API_HASH_RE.fullmatch("short")


def test_missing_telethon_is_a_clear_error_before_any_question(monkeypatch):
    import builtins
    import sys

    real_import = builtins.__import__

    def no_telethon(name, *a, **k):
        if name == "telethon":
            raise ImportError(name)
        return real_import(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", no_telethon)
    monkeypatch.setattr("builtins.input", lambda prompt: pytest.fail("asked a question"))
    with pytest.raises(SystemExit) as e:
        tg_setup.main()
    assert sys.executable in str(e.value) and "pip install -r requirements.txt" in str(e.value)
