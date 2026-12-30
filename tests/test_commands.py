"""`python -m hh groups` and `review`."""
import pytest
from sqlalchemy.orm import sessionmaker

from hh import commands, db, scanner
from hh.tg import GroupInfo


@pytest.fixture(autouse=True)
def factory(monkeypatch, tmp_path):
    engine = db.make_engine(f"sqlite:///{tmp_path / 'test.db'}")
    db.init_db(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db, "Session", factory)
    monkeypatch.setattr(db, "init_db", lambda bind=None: None)
    monkeypatch.setattr(scanner, "LOCK_PATH", tmp_path / "scan.lock")
    return factory


class FakeTg:
    def __init__(self, found=(), error=None):
        self.found, self.error = list(found), error

    async def dialogs(self):
        return self.found

    async def add_group(self, query):
        if self.error:
            raise self.error
        return (self.found[0] if len(self.found) == 1 else None), self.found


def test_list_and_remove(factory):
    assert "No Telegram groups" in commands.groups_list()
    with factory() as s:
        db.upsert_tg_group(s, -1001, "Python Jobs")
        s.commit()
    assert "Python Jobs\n  id -1001, not read yet" in commands.groups_list()
    assert commands.groups_remove(-1001).startswith("Disabled")
    assert commands.groups_remove(-5).startswith("No such group")
    with factory() as s:  # the row stays, so a folder sync does not bring the group back
        assert [(g.chat_id, g.enabled) for g in db.tg_groups(s)] == [(-1001, False)]


def test_add():
    one = GroupInfo(-1001, "Python Jobs", None)
    bot = GroupInfo(5, "vacancy bot", None, is_bot=True)
    assert "Added: Python Jobs (-1001)" in commands.groups_add("python", FakeTg([one]))
    assert "never marked as read" in commands.groups_add("vacancy", FakeTg([bot]))
    assert "2 match" in commands.groups_add("jobs", FakeTg([one, bot]))
    assert "No group or channel" in commands.groups_add("x", FakeTg())
    assert "Python Jobs: -1001" in commands.groups_add("", FakeTg([one]))
    assert "no groups" in commands.groups_add("", FakeTg())
    assert commands.groups_add("x", FakeTg(error=RuntimeError("boom"))) == "Could not look that up: boom"


def test_add_waits_for_a_running_scan():
    with scanner.lock():
        assert "scan is running" in commands.groups_add("x", FakeTg())


def test_add_without_telegram_set_up():
    assert "tg-setup" in commands.groups_add("x")


def test_review_without_rejected_vacancies():
    class Bot:
        admin_id = 1

    assert commands.review(bot=Bot()) == "No rejected vacancies yet."
    assert commands.review(reset=True, bot=Bot()) == "No rejected vacancies yet."
