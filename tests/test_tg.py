import asyncio
import datetime
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import sessionmaker

from hh import db, tg

NOW = datetime.datetime.now(datetime.timezone.utc)
LONG = "We are hiring a Python developer, remote, salary 300k. Write to @hr_anna or hr@acme.io. " * 2


def msg(mid, text=LONG, age_days=0, sender=None, action=None, entities=None):
    return SimpleNamespace(id=mid, message=text, date=NOW - datetime.timedelta(days=age_days),
                           sender=sender, action=action, entities=entities)


class FakeClient:
    """Telethon-shaped: `chats` maps chat id -> messages (newest first)."""

    def __init__(self, chats=None, authorized=True, unknown=(), dialogs=()):
        self.chats, self.authorized, self.unknown = chats or {}, authorized, set(unknown)
        self.dialog_list = list(dialogs)
        self.calls, self.connected, self.primed = [], False, False

    async def connect(self):
        self.connected = True

    async def disconnect(self):
        self.connected = False

    async def is_user_authorized(self):
        return self.authorized

    async def get_dialogs(self):
        self.primed = True

    async def get_input_entity(self, chat_id):
        if chat_id in self.unknown and not self.primed:
            raise ValueError("not cached")
        if chat_id not in self.chats:
            raise ValueError("no such chat")
        return chat_id

    async def iter_messages(self, entity, limit=None, min_id=0):
        self.calls.append((entity, limit, min_id))
        value = self.chats[entity]
        if isinstance(value, Exception):
            raise value
        n = 0
        for m in value:
            if m.id <= min_id:
                continue
            if limit is not None and n >= limit:
                return
            n += 1
            yield m

    async def iter_dialogs(self):
        for d in self.dialog_list:
            yield d

    async def get_entity(self, name):
        raise ValueError(f"no such user or chat: {name}")


@pytest.fixture
def factory():
    engine = db.make_engine("sqlite://")
    db.init_db(engine)
    return sessionmaker(engine, expire_on_commit=False)


def add_group(factory, chat_id=-1001, title="Jobs", username=None, **over):
    with factory() as s:
        g, _ = db.upsert_tg_group(s, chat_id, title, username)
        for k, v in over.items():
            setattr(g, k, v)
        s.commit()


def stored(factory):
    with factory() as s:
        return s.query(db.TgVacancy).order_by(db.TgVacancy.message_id).all()


def run(coro):
    return asyncio.run(coro)


class TestPostContacts:
    def test_handles_emails_phones_and_links(self):
        text = "Write @hr_anna or t.me/recruiter_bob, mail hr@acme.io, call +7 999 123-45-67. https://acme.io/apply"
        found = tg.post_contacts(text)
        assert found["handles"] == ["@hr_anna", "@recruiter_bob"]
        assert found["emails"] == ["hr@acme.io"]
        assert found["phones"] == ["+79991234567"]

    def test_email_is_not_a_handle_and_bots_are_skipped(self):
        found = tg.post_contacts("mail anna@acme.io, apply via @jobs_bot or t.me/joinchat/abc")
        assert "handles" not in found and found["emails"] == ["anna@acme.io"]

    def test_hidden_links_are_kept(self):
        assert tg.post_contacts("apply", ["https://acme.io/apply", "mailto:x@y.z"])["links"] == ["https://acme.io/apply"]

    def test_nothing_found(self):
        assert tg.post_contacts("just text") == {}


class TestHelpers:
    def test_hash_ignores_case_and_spacing(self):
        assert tg.text_hash("Hello   World") == tg.text_hash("hello world\n")
        assert tg.text_hash("a") != tg.text_hash("b")

    def test_message_links(self):
        assert tg.message_link(-1001234567890, 5, "jobs") == "https://t.me/jobs/5"
        assert tg.message_link(-1001234567890, 5) == "https://t.me/c/1234567890/5"
        assert tg.message_link(-4242, 5) is None

    def test_sender_name(self):
        user = SimpleNamespace(first_name="Anna", last_name="K", username=None, bot=False)
        assert tg._sender_name(SimpleNamespace(sender=user)) == "Anna K"
        user.username = "anna"
        assert tg._sender_name(SimpleNamespace(sender=user)) == "@anna"
        assert tg._sender_name(SimpleNamespace(sender=None)) is None
        assert tg._sender_name(SimpleNamespace(sender=SimpleNamespace(title="Channel"))) is None
        assert tg._sender_name(SimpleNamespace(sender=SimpleNamespace(first_name="B", username="b", bot=True))) is None


class TestScan:
    def test_stores_new_messages_with_link_sender_and_contacts(self, factory):
        add_group(factory, -1001234567890, "Jobs", "jobs")
        anna = SimpleNamespace(first_name="Anna", last_name=None, username="anna", bot=False)
        client = FakeClient({-1001234567890: [msg(7, sender=anna)]})
        result = run(tg.scan(client, factory))
        assert (result.groups, result.read, result.new) == (1, 1, 1)
        assert result.pending_match == 1
        (v,) = stored(factory)
        assert v.url == "https://t.me/jobs/7" and v.sender == "@anna" and v.chat_title == "Jobs"
        assert v.contacts["handles"] == ["@hr_anna"] and v.contacts["emails"] == ["hr@acme.io"]
        assert v.is_matching is None and v.sent_to_tg is False

    def test_second_scan_reads_only_newer_messages(self, factory):
        add_group(factory)
        client = FakeClient({-1001: [msg(2, LONG + "two"), msg(1, LONG + "one")]})
        run(tg.scan(client, factory))
        client.chats[-1001].insert(0, msg(3, LONG + "three"))
        result = run(tg.scan(client, factory))
        assert client.calls[-1][2] == 2          # min_id = newest already read
        assert (result.read, result.new) == (1, 1)
        assert [v.message_id for v in stored(factory)] == [1, 2, 3]

    def test_first_scan_stops_at_the_backfill_window(self, factory):
        add_group(factory)
        client = FakeClient({-1001: [msg(3, LONG + "a", age_days=1), msg(2, LONG + "b", age_days=10), msg(1, LONG + "c", age_days=11)]})
        result = run(tg.scan(client, factory, backfill=3))
        assert [v.message_id for v in stored(factory)] == [3] and result.read == 1
        with factory() as s:
            assert s.get(db.TgGroup, -1001).last_message_id == 3   # old ones are never revisited

    def test_short_empty_and_service_messages_are_skipped(self, factory):
        add_group(factory)
        client = FakeClient({-1001: [msg(4, "hi"), msg(3, ""), msg(2, LONG, action=object()), msg(1, None)]})
        result = run(tg.scan(client, factory))
        assert (result.new, result.skipped) == (0, 4)
        with factory() as s:
            assert s.get(db.TgGroup, -1001).last_message_id == 4

    def test_same_post_in_two_groups_or_twice_is_stored_once(self, factory):
        add_group(factory, -1001, "A")
        add_group(factory, -1002, "B")
        client = FakeClient({-1001: [msg(1, LONG)], -1002: [msg(5, "  " + LONG.upper()), msg(4, LONG + "different")]})
        result = run(tg.scan(client, factory))
        assert (result.new, result.duplicates) == (2, 1)

    def test_disabled_groups_are_not_read(self, factory):
        add_group(factory, enabled=False)
        client = FakeClient({-1001: [msg(1)]})
        result = run(tg.scan(client, factory))
        assert result.groups == 0 and client.calls == [] and stored(factory) == []

    def test_a_broken_group_is_reported_and_the_others_still_read(self, factory):
        add_group(factory, -1001, "Broken")
        add_group(factory, -1002, "Fine")
        client = FakeClient({-1001: RuntimeError("flood wait"), -1002: [msg(1)]})
        result = run(tg.scan(client, factory))
        assert result.failed == ["Broken"] and result.new == 1
        with factory() as s:
            assert s.get(db.TgGroup, -1001).last_message_id is None   # retried from the same place next time
        assert "Broken" in result.summary()

    def test_uncached_chat_loads_the_dialog_list_once(self, factory):
        add_group(factory)
        client = FakeClient({-1001: [msg(1)]}, unknown=[-1001])
        result = run(tg.scan(client, factory))
        assert client.primed and result.new == 1

    def test_message_limit_per_group(self, factory):
        add_group(factory)
        client = FakeClient({-1001: [msg(i, LONG + str(i)) for i in range(5, 0, -1)]})
        result = run(tg.scan(client, factory, max_messages=2))
        assert result.new == 2

    def test_summary_without_groups_points_to_addgroup(self):
        assert "/addgroup" in tg.TgScanResult().summary()


class TestFindGroups:
    @staticmethod
    def dialog(chat_id, title, group=True, username=None):
        return SimpleNamespace(id=chat_id, is_group=group, is_channel=group,
                               entity=SimpleNamespace(title=title, username=username))

    @pytest.fixture
    def client(self):
        return FakeClient(dialogs=[
            self.dialog(-1001, "Python Jobs", username="pyjobs"), self.dialog(-1002, "Remote Jobs"),
            self.dialog(-1003, "Cooking"), self.dialog(42, "Some person", group=False)])

    def test_by_title_part_case_insensitive(self, client):
        found = run(tg.find_groups(client, "jobs"))
        assert [g.chat_id for g in found] == [-1001, -1002]

    def test_by_id_with_or_without_the_channel_prefix(self, client):
        assert [g.chat_id for g in run(tg.find_groups(client, "-1003"))] == [-1003]
        assert [g.chat_id for g in run(tg.find_groups(client, "1003"))] == [-1003]

    def test_private_chats_are_never_groups(self, client):
        assert run(tg.find_groups(client, "person")) == []
        assert [g.title for g in run(tg.list_dialogs(client))] == ["Python Jobs", "Remote Jobs", "Cooking"]


class TestTgSource:
    def make(self, factory, client):
        return tg.TgSource(factory, lambda: client)

    def test_scan_connects_reads_and_disconnects(self, factory):
        add_group(factory)
        client = FakeClient({-1001: [msg(1)]})
        result = run(self.make(factory, client).scan())
        assert result.new == 1 and client.connected is False

    def test_scan_without_groups_does_not_connect(self, factory):
        client = FakeClient()
        client.connect = None  # would blow up if called
        assert run(self.make(factory, client).scan()).groups == 0

    def test_not_logged_in_is_a_clear_error_and_disconnects(self, factory):
        add_group(factory)
        client = FakeClient({-1001: []}, authorized=False)
        with pytest.raises(tg.TgConfigError, match="tg-login"):
            run(self.make(factory, client).scan())
        assert client.connected is False

    def test_add_group_stores_a_single_match(self, factory):
        client = FakeClient(dialogs=[TestFindGroups.dialog(-1001, "Python Jobs"), TestFindGroups.dialog(-1002, "Cooking")])
        added, found = run(self.make(factory, client).add_group("python"))
        assert added.chat_id == -1001 and len(found) == 1
        with factory() as s:
            assert [g.chat_id for g in db.tg_groups(s)] == [-1001]

    def test_add_group_with_several_matches_stores_nothing(self, factory):
        client = FakeClient(dialogs=[TestFindGroups.dialog(-1001, "Jobs A"), TestFindGroups.dialog(-1002, "Jobs B")])
        added, found = run(self.make(factory, client).add_group("jobs"))
        assert added is None and len(found) == 2
        with factory() as s:
            assert db.tg_groups(s) == []

    def test_operations_do_not_overlap(self, factory):
        add_group(factory)
        active, peak = 0, 0

        class Slow(FakeClient):
            async def connect(self):
                nonlocal active, peak
                active += 1
                peak = max(peak, active)
                await asyncio.sleep(0.01)

            async def disconnect(self):
                nonlocal active
                active -= 1

        source = tg.TgSource(factory, lambda: Slow({-1001: []}))

        async def go():
            await asyncio.gather(source.scan(), source.dialogs())

        run(go())
        assert peak == 1


class TestConfig:
    def test_configured_needs_both(self, monkeypatch):
        assert tg.configured() is False
        monkeypatch.setenv("TG_API_ID", "123")
        assert tg.configured() is False
        monkeypatch.setenv("TG_API_HASH", "abc")
        assert tg.configured() is True

    def test_read_config(self, monkeypatch):
        with pytest.raises(tg.TgConfigError, match="TG_API_ID"):
            tg.read_config()
        monkeypatch.setenv("TG_API_ID", "123")
        monkeypatch.setenv("TG_API_HASH", "abc")
        monkeypatch.setenv("TG_SESSION", "/x/sess")
        assert tg.read_config() == (123, "abc", "/x/sess")
        monkeypatch.setenv("TG_API_ID", "not-a-number")
        with pytest.raises(tg.TgConfigError):
            tg.read_config()

    def test_backfill_days(self, monkeypatch):
        assert tg.backfill_days() == tg.DEFAULT_BACKFILL_DAYS
        monkeypatch.setenv("TG_BACKFILL_DAYS", "7")
        assert tg.backfill_days() == 7
        monkeypatch.setenv("TG_BACKFILL_DAYS", "x")
        assert tg.backfill_days() == tg.DEFAULT_BACKFILL_DAYS


class TestFindGroupsByName:
    """@username / t.me link lookups go to Telegram; plain text is a title search first."""

    def client(self, entity):
        c = FakeClient(dialogs=[TestFindGroups.dialog(-1001, "Python Jobs")])

        async def get_entity(name):
            c.asked = name
            if isinstance(entity, Exception):
                raise entity
            return entity

        c.get_entity = get_entity
        return c

    def channel(self):
        from telethon.tl.types import Channel

        return Channel(id=777, title="Public Jobs", photo=None, date=NOW, username="pubjobs", megagroup=True)

    @pytest.mark.parametrize("query", ["@pubjobs", "https://t.me/pubjobs", "t.me/pubjobs/"])
    def test_username_and_links_are_resolved_by_telegram(self, query):
        c = self.client(self.channel())
        (g,) = run(tg.find_groups(c, query))
        assert c.asked == "pubjobs" and g.chat_id == -1000000000777 and g.title == "Public Jobs" and g.username == "pubjobs"

    def test_a_user_is_not_a_group(self):
        from telethon.tl.types import User

        assert run(tg.find_groups(self.client(User(id=5, first_name="x")), "@someone")) == []

    def test_unknown_name_and_private_invite_links_find_nothing(self):
        assert run(tg.find_groups(self.client(ValueError("no")), "@nobody1")) == []
        c = self.client(self.channel())
        assert run(tg.find_groups(c, "https://t.me/+AbCdEf")) == [] and not hasattr(c, "asked")

    def test_a_plain_word_is_a_title_search_before_a_username(self):
        c = self.client(self.channel())
        assert [g.chat_id for g in run(tg.find_groups(c, "python"))] == [-1001] and not hasattr(c, "asked")
        assert [g.title for g in run(tg.find_groups(c, "pubjobs"))] == ["Public Jobs"]   # falls back to the username
