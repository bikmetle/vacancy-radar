import fakeredis
import fakeredis.aioredis
import pytest

from hh import bridge, config


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch):
    """No test may read the real .env or talk to the real environment."""
    monkeypatch.setattr(config, "load_dotenv", lambda *a, **k: None)
    for var in ("HH_EMAIL", "REDIS_URL", "HH_REDIS_PREFIX", "HH_CODE_TIMEOUT", "HH_DB_URL",
                "TG_FOLDER", "TG_MARK_READ", "TG_API_ID", "TG_API_HASH", "TG_SESSION", "TG_MAX_AGE_DAYS", "OPENAI_KEY", "OPENAI_API_KEY", "OPENAI_MODEL", "AI_BASE_URL", "CV_PATH", "HH_MATCH_LIMIT", "HH_FIND_CONTACTS", "HABR_SCAN", "HABR_SCAN_PAGES",
                "FG_SCAN", "FG_QUERY", "FG_LOCATIONS", "FG_EXPERIENCE", "FG_FRESHNESS_DAYS", "FG_SCAN_PAGES"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture(autouse=True)
def offline_contacts(monkeypatch):
    """No test may search the internet for company contacts."""
    from hh import contacts

    monkeypatch.setattr(contacts, "http_get", lambda url, data=None: None)


@pytest.fixture
def redis_server():
    return fakeredis.FakeServer()


@pytest.fixture
def sync_redis(redis_server):
    return fakeredis.FakeRedis(server=redis_server, decode_responses=True)


@pytest.fixture
def async_redis(redis_server):
    return fakeredis.aioredis.FakeRedis(server=redis_server, decode_responses=True)


@pytest.fixture
def keys():
    return bridge.Keys("test")


@pytest.fixture
def tg(sync_redis):
    return bridge.TelegramBridge(timeout=5, prefix="test", client=sync_redis)
