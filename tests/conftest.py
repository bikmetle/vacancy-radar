import pytest

from hh import config


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch):
    """No test may read the real .env or talk to the real environment."""
    monkeypatch.setattr(config, "load_dotenv", lambda *a, **k: None)
    for var in ("HH_EMAIL", "HH_CODE_TIMEOUT", "SEARCH_DOH_URL", "TG_BOT_TOKEN", "TG_ADMIN_ID", "BAYT_SCAN", "BAYT_QUERY", "BAYT_LOCATIONS", "BAYT_FRESHNESS_DAYS", "BAYT_SCAN_PAGES", "HH_DB_URL",
                "TG_FOLDER", "TG_MARK_READ", "TG_API_ID", "TG_API_HASH", "TG_SESSION", "TG_MAX_AGE_DAYS", "OPENAI_KEY", "OPENAI_API_KEY", "OPENAI_MODEL", "AI_BASE_URL", "CV_PATH", "HH_MATCH_LIMIT", "HH_FIND_CONTACTS", "HABR_SCAN", "HABR_SCAN_PAGES",
                "FG_SCAN", "FG_QUERY", "FG_LOCATIONS", "FG_EXPERIENCE", "FG_FRESHNESS_DAYS", "FG_SCAN_PAGES"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture(autouse=True)
def offline_contacts(monkeypatch):
    """No test may search the internet for company contacts."""
    from hh import contacts

    monkeypatch.setattr(contacts, "http_get", lambda url, data=None: None)
