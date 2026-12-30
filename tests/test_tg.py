import asyncio
import datetime
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import sessionmaker

from hh import contacts as hhcontacts
from hh import db, tg

NOW = datetime.datetime.now(datetime.timezone.utc)
LONG = "We are hiring a Python developer, remote, salary 300k. Write to @hr_anna or hr@acme.io. " * 2
TT = "https://teletype.in/@acme/python-dev"
TT_PAGE = """<html><head><title>t</title><script>var x=1</script></head><body><nav>Menu Login</nav>
<article><h1>Python developer</h1><p>Remote,   300k.</p><p>Send CV to jobs@acme.io</p></article>
<footer>Teletype footer</footer></body></html>"""


def msg(mid, text=LONG, age_days=0, sender=None, action=None, entities=None, out=False):
    return SimpleNamespace(id=mid, message=text, date=NOW - datetime.timedelta(days=age_days),
                           sender=sender, action=action, entities=entities, out=out)


def dialog(chat_id, name="Jobs", group=True, channel=True, unread=10, read_max=0, username=None, bot=None):
    """A group / channel; `bot=True` is a chat with a bot, `bot=False` a chat with a person."""
    if bot is not None:
        group = channel = False
    return SimpleNamespace(
        id=chat_id, name=name, is_group=group, is_channel=channel, is_user=bot is not None,
        entity=SimpleNamespace(title=name, username=username, bot=bool(bot)),
        input_entity=chat_id, dialog=SimpleNamespace(read_inbox_max_id=read_max), unread_count=unread)


def peer(chat_id):
    """InputPeer for a marked channel id, as stored in a Telegram folder."""
    from telethon.tl.types import InputPeerChannel

    return InputPeerChannel(channel_id=-chat_id - 10**12, access_hash=0)


def folder(title="Job", include=(), **over):
    data = dict(title=title, include_peers=[peer(c) for c in include], pinned_peers=[], exclude_peers=[],
                groups=False, broadcasts=False)
    return SimpleNamespace(**{**data, **over})


class FakeClient:
    """Telethon-shaped. `messages`: chat id -> messages, newest first."""

    def __init__(self, messages=None, dialogs=None, folders=(), authorized=True):
        self.messages, self.folders, self.authorized = messages or {}, list(folders), authorized
        self.dialog_list = list(dialogs if dialogs is not None else [dialog(c) for c in self.messages])
        self.calls, self.acks, self.ack_error, self.connected = [], [], None, False

    async def send_read_acknowledge(self, entity, max_id=None):
        if self.ack_error:
            raise self.ack_error
        self.acks.append((entity, max_id))

    async def connect(self):
        self.connected = True

    async def disconnect(self):
        self.connected = False

    async def is_user_authorized(self):
        return self.authorized

    async def __call__(self, request):
        return SimpleNamespace(filters=[SimpleNamespace(), *self.folders])  # the first is the default "all chats"

    async def iter_dialogs(self):
        for d in self.dialog_list:
            yield d

    async def iter_messages(self, entity, limit=None, min_id=0):
        self.calls.append((entity, limit, min_id))
        value = self.messages[entity]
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

    async def get_entity(self, name):
        raise ValueError(f"no such user or chat: {name}")


@pytest.fixture
def factory():
    engine = db.make_engine("sqlite://")
    db.init_db(engine)
    return sessionmaker(engine, expire_on_commit=False)


@pytest.fixture
def pages(monkeypatch):
    """Fake web for description pages: url -> html. Records the requests."""
    web, calls = {}, []

    def get(url, data=None):
        calls.append(url)
        return web.get(url)

    monkeypatch.setattr(hhcontacts, "http_get", get)
    web["calls"] = calls
    return web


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


class TestDescriptionPages:
    def test_links_in_text_and_behind_link_text(self):
        assert tg.description_links(f"Details: {TT}.") == [TT]
        assert tg.description_links("see (https://www.teletype.in/@a/b)") == ["https://www.teletype.in/@a/b"]
        assert tg.description_links("apply", ["https://teletype.in/@x/y", TT, TT]) == ["https://teletype.in/@x/y", TT]

    def test_telegraph_pages_too(self):
        assert tg.description_links("https://telegra.ph/Python-dev-12-20 and https://www.telegra.ph/x-1") == [
            "https://telegra.ph/Python-dev-12-20", "https://www.telegra.ph/x-1"]

    def test_other_sites_and_bare_homepage_are_ignored(self):
        assert tg.description_links(
            "https://example.com/job https://teletype.in/ https://telegra.ph/ https://notteletype.in/@a/b "
            "https://faketelegra.ph/x https://telegra.ph.evil.com/x") == []

    def test_at_most_two_pages(self):
        text = " ".join(f"https://teletype.in/@a/{i}" for i in range(5))
        assert len(tg.description_links(text)) == tg.MAX_LINKED_PAGES

    def test_page_text_is_the_article_only(self):
        text = tg.page_text(TT_PAGE)
        assert text == "Python developer\nRemote, 300k.\nSend CV to jobs@acme.io"

    def test_page_without_article_falls_back_to_the_body(self):
        assert tg.page_text("<html><body><p>Hello</p><script>x</script></body></html>") == "Hello"
        assert tg.page_text(None) == ""

    def test_long_page_is_cut(self):
        assert len(tg.page_text("<article>" + "word " * 5000 + "</article>")) == tg.LINKED_PAGE_LIMIT

    def test_fetch_labels_each_page_and_retries_once(self, pages):
        pages[TT] = TT_PAGE
        text = tg.fetch_description([TT])
        assert text.startswith(f"[{TT}]\nPython developer") and pages["calls"] == [TT]
        assert tg.fetch_description(["https://teletype.in/@a/gone"]) is None
        assert pages["calls"][-2:] == ["https://teletype.in/@a/gone"] * 2


class TestScanUnread:
    def test_only_unread_messages_are_taken(self, factory):
        add_group(factory)
        client = FakeClient({-1001: [msg(7, LONG + "7"), msg(6, LONG + "6"), msg(5, LONG + "5"), msg(4, LONG + "4")]},
                            [dialog(-1001, read_max=5)])
        result = run(tg.scan(client, factory))
        assert [v.message_id for v in stored(factory)] == [6, 7]
        assert (result.groups, result.read, result.new, result.pending_check) == (1, 2, 2, 2)

    def test_a_message_is_taken_once_even_while_it_stays_unread(self, factory):
        add_group(factory)
        client = FakeClient({-1001: [msg(2, LONG + "2"), msg(1, LONG + "1")]}, [dialog(-1001)])
        run(tg.scan(client, factory))
        client.messages[-1001].insert(0, msg(3, LONG + "3"))
        result = run(tg.scan(client, factory))
        assert client.calls[-1][2] == 2          # min_id = newest already taken
        assert (result.read, result.new) == (1, 1)
        assert [v.message_id for v in stored(factory)] == [1, 2, 3]

    def test_a_chat_with_nothing_unread_is_not_read(self, factory):
        add_group(factory)
        client = FakeClient({-1001: [msg(1)]}, [dialog(-1001, unread=0)])
        result = run(tg.scan(client, factory))
        assert client.calls == [] and result.read == 0 and stored(factory) == []
        with factory() as s:
            assert s.get(db.TgGroup, -1001).last_scanned_at is not None

    def test_old_unread_messages_are_ignored_but_not_revisited(self, factory):
        add_group(factory)
        client = FakeClient({-1001: [msg(3, LONG + "a", age_days=1), msg(2, LONG + "b", age_days=10), msg(1, LONG + "c", age_days=11)]})
        result = run(tg.scan(client, factory, max_age=3))
        assert [v.message_id for v in stored(factory)] == [3] and result.read == 1

    def test_own_messages_are_skipped(self, factory):
        add_group(factory)
        client = FakeClient({-1001: [msg(2, out=True), msg(1, LONG + "x")]})
        assert run(tg.scan(client, factory)).new == 1

    def test_stored_with_link_sender_and_contacts(self, factory):
        add_group(factory, -1001234567890, "Jobs", "jobs")
        anna = SimpleNamespace(first_name="Anna", last_name=None, username="anna", bot=False)
        client = FakeClient({-1001234567890: [msg(7, sender=anna)]})
        run(tg.scan(client, factory))
        (v,) = stored(factory)
        assert v.url == "https://t.me/jobs/7" and v.sender == "@anna" and v.chat_title == "Jobs"
        assert v.contacts["handles"] == ["@hr_anna"] and v.contacts["emails"] == ["hr@acme.io"]
        assert (v.is_vacancy, v.is_matching, v.sent_to_tg, v.linked_text) == (None, None, False, None)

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

    def test_a_chat_the_account_left_is_reported(self, factory):
        add_group(factory, -1001, "Gone")
        result = run(tg.scan(FakeClient({}, []), factory))
        assert result.failed == ["Gone"]

    def test_message_limit_per_group(self, factory):
        add_group(factory)
        client = FakeClient({-1001: [msg(i, LONG + str(i)) for i in range(5, 0, -1)]})
        assert run(tg.scan(client, factory, max_messages=2)).new == 2

    def test_summary_without_groups_points_to_addgroup(self):
        assert "groups add" in tg.TgScanResult().summary()


class TestMarkRead:
    def test_a_group_is_marked_read_up_to_its_newest_message(self, factory):
        add_group(factory)
        client = FakeClient({-1001: [msg(7, LONG + "7"), msg(6, LONG + "6"), msg(5, "short")]}, [dialog(-1001, read_max=4)])
        result = run(tg.scan(client, factory))
        assert client.acks == [(-1001, 7)] and result.marked_read == 1
        assert "Marked 1 groups as read" in result.summary()

    def test_messages_are_stored_before_the_chat_is_marked(self, factory):
        add_group(factory)
        client = FakeClient({-1001: [msg(2, LONG + "2"), msg(1, LONG + "1")]})
        seen = []
        original = client.send_read_acknowledge

        async def check(entity, max_id=None):
            seen.append(len(stored(factory)))     # read from another session: only committed rows count
            await original(entity, max_id=max_id)

        client.send_read_acknowledge = check
        run(tg.scan(client, factory))
        assert seen == [2]

    def test_nothing_unread_means_nothing_to_mark(self, factory):
        add_group(factory)
        client = FakeClient({-1001: [msg(1)]}, [dialog(-1001, unread=0)])
        assert run(tg.scan(client, factory)).marked_read == 0 and client.acks == []

    def test_a_private_chat_is_never_marked(self, factory):
        add_group(factory, 42, "Some person")
        person = dialog(42, "Some person", group=False, channel=False)
        client = FakeClient({42: [msg(1)]}, [person])
        run(tg.scan(client, factory))
        assert client.acks == []

    def test_it_can_be_turned_off(self, factory, monkeypatch):
        add_group(factory)
        client = FakeClient({-1001: [msg(1)]})
        monkeypatch.setenv("TG_MARK_READ", "0")
        assert run(tg.scan(client, factory)).new == 1 and client.acks == []
        # switched on later: what was stored while it was off is marked at the next scan
        assert run(tg.scan(client, factory, mark_read=True)).marked_read == 1 and client.acks == [(-1001, 1)]

    def test_never_marks_up_to_message_zero_which_would_mean_everything(self, factory):
        add_group(factory)
        client = FakeClient({-1001: []}, [dialog(-1001, unread=5)])   # unread counter, but no messages came back
        assert run(tg.scan(client, factory)).marked_read == 0 and client.acks == []

    def test_a_failed_group_is_not_marked(self, factory):
        add_group(factory, -1001, "Broken")
        client = FakeClient({-1001: RuntimeError("flood wait")})
        run(tg.scan(client, factory))
        assert client.acks == []

    def test_a_failed_mark_does_not_fail_the_scan_or_lose_messages(self, factory):
        add_group(factory)
        client = FakeClient({-1001: [msg(1)]})
        client.ack_error = RuntimeError("flood wait")
        result = run(tg.scan(client, factory))
        assert result.new == 1 and result.failed == [] and result.marked_read == 0
        with factory() as s:
            assert s.get(db.TgGroup, -1001).last_message_id == 1


class TestScanTeletype:
    def test_description_page_is_stored_with_the_message_and_feeds_contacts(self, factory, pages):
        pages[TT] = TT_PAGE
        add_group(factory)
        client = FakeClient({-1001: [msg(1, f"Python developer wanted, remote. Details here: {TT} (acme, since 2010) ok")]})
        run(tg.scan(client, factory))
        (v,) = stored(factory)
        assert v.linked_text.startswith(f"[{TT}]\nPython developer") and "jobs@acme.io" in v.linked_text
        assert v.contacts["emails"] == ["jobs@acme.io"]

    def test_telegraph_description_is_stored_too(self, factory, pages):
        url = "https://telegra.ph/Python-dev-12-20"
        pages[url] = "<html><body><header>Telegraph</header><article id='_tl_editor'><h1>Python dev</h1><p>Remote</p></article></body></html>"
        add_group(factory)
        run(tg.scan(FakeClient({-1001: [msg(1, f"Python developer, remote, details: {url} - write to us today please")]}), factory))
        assert stored(factory)[0].linked_text == f"[{url}]\nPython dev\nRemote"

    def test_a_short_teaser_is_kept_when_it_has_a_description_page(self, factory, pages):
        pages[TT] = TT_PAGE
        add_group(factory)
        client = FakeClient({-1001: [msg(1, f"Python dev {TT}")]})
        result = run(tg.scan(client, factory))
        assert result.new == 1 and result.skipped == 0

    def test_link_hidden_behind_text_is_followed(self, factory, pages):
        pages[TT] = TT_PAGE
        add_group(factory)
        link = SimpleNamespace(url=TT)
        client = FakeClient({-1001: [msg(1, "Python developer, remote - details in the post", entities=[link])]})
        run(tg.scan(client, factory))
        assert stored(factory)[0].linked_text.startswith(f"[{TT}]")

    def test_an_unreadable_page_does_not_lose_the_message(self, factory, pages):
        add_group(factory)
        client = FakeClient({-1001: [msg(1, f"Python developer wanted, remote. Details: {TT} and more text here ok")]})
        result = run(tg.scan(client, factory))
        assert result.new == 1 and stored(factory)[0].linked_text is None

    def test_same_teaser_with_different_pages_is_not_a_duplicate(self, factory, pages):
        add_group(factory)
        teaser = "Python developer wanted, remote, details in the linked page of the vacancy, apply today"
        a, b = "https://teletype.in/@acme/one", "https://teletype.in/@acme/two"
        client = FakeClient({-1001: [msg(2, teaser, entities=[SimpleNamespace(url=b)]),
                                     msg(1, teaser, entities=[SimpleNamespace(url=a)])]})
        assert run(tg.scan(client, factory)).new == 2


class TestFolder:
    def test_groups_of_the_folder_are_added_and_read(self, factory):
        a, b, other = -1000000000001, -1000000000002, -1000000000003
        client = FakeClient(
            {a: [msg(1, LONG + "a")], b: [msg(1, LONG + "b")], other: [msg(1, LONG + "o")]},
            [dialog(a, "A", username="agroup"), dialog(b, "B"), dialog(other, "Other")],
            folders=[folder("Job", [a, b]), folder("Other folder", [other])])
        result = run(tg.scan(client, factory, folder="job"))   # the name is matched case-insensitively
        assert (result.folder_groups, result.new_groups, result.groups, result.new) == (2, 2, 2, 2)
        with factory() as s:
            groups = {g.chat_id: g for g in db.tg_groups(s)}
        assert set(groups) == {a, b} and groups[a].title == "A" and groups[a].username == "agroup"
        assert "2 new from the folder" in result.summary()

    def test_known_groups_are_left_alone_so_a_disabled_one_stays_off(self, factory):
        a, b = -1000000000001, -1000000000002
        add_group(factory, a, "A", enabled=False)
        client = FakeClient({a: [msg(1)], b: [msg(1, LONG + "b")]}, [dialog(a, "A"), dialog(b, "B")],
                            folders=[folder("Job", [a, b])])
        result = run(tg.scan(client, factory, folder="Job"))
        assert (result.new_groups, result.groups, result.new) == (1, 1, 1)
        with factory() as s:
            assert s.get(db.TgGroup, a).enabled is False

    def test_a_second_scan_does_not_add_again(self, factory):
        a = -1000000000001
        client = FakeClient({a: [msg(1)]}, [dialog(a)], folders=[folder("Job", [a])])
        run(tg.scan(client, factory, folder="Job"))
        assert run(tg.scan(client, factory, folder="Job")).new_groups == 0

    def test_folder_that_includes_all_groups_or_channels_and_excludes(self, factory):
        g, c, x, user = -1000000000001, -1000000000002, -1000000000003, 42
        dialogs = [dialog(g, "G", group=True), dialog(c, "C", group=False), dialog(x, "X", group=True),
                   dialog(user, "Person", group=False, channel=False)]
        by_type = folder("Job", groups=True, broadcasts=True, exclude_peers=[peer(x)])
        found = run(tg.folder_dialogs(FakeClient(folders=[by_type]), "Job", dialogs))
        assert [d.name for d in found] == ["G", "C"]
        only_groups = folder("Job", groups=True)
        assert [d.name for d in run(tg.folder_dialogs(FakeClient(folders=[only_groups]), "Job", dialogs))] == ["G", "X"]

    def test_pinned_chats_count_and_titles_may_be_wrapped(self):
        g = -1000000000001
        f = folder(title=SimpleNamespace(text="Job"), pinned_peers=[peer(g)])
        found = run(tg.folder_dialogs(FakeClient(folders=[f]), "job", [dialog(g, "G")]))
        assert [d.name for d in found] == ["G"]

    def test_unknown_folder_lists_the_existing_ones(self, factory):
        client = FakeClient({}, [], folders=[folder("Work"), folder("Home")])
        with pytest.raises(tg.TgConfigError) as e:
            run(tg.scan(client, factory, folder="Job"))
        assert "'Job' not found" in str(e.value) and "'Work', 'Home'" in str(e.value) and "TG_FOLDER" in str(e.value)

    def test_without_a_folder_only_stored_groups_are_read(self, factory):
        client = FakeClient({-1001: [msg(1)]}, folders=[folder("Job", [-1001])])
        assert run(tg.scan(client, factory)).groups == 0


class TestFindGroups:
    @pytest.fixture
    def client(self):
        return FakeClient(dialogs=[
            dialog(-1001, "Python Jobs", username="pyjobs"), dialog(-1002, "Remote Jobs"),
            dialog(-1003, "Cooking"), dialog(42, "Some person", group=False, channel=False)])

    def test_by_title_part_case_insensitive(self, client):
        assert [g.chat_id for g in run(tg.find_groups(client, "jobs"))] == [-1001, -1002]

    def test_by_id_with_or_without_the_channel_prefix(self, client):
        assert [g.chat_id for g in run(tg.find_groups(client, "-1003"))] == [-1003]
        assert [g.chat_id for g in run(tg.find_groups(client, "1003"))] == [-1003]

    def test_private_chats_are_never_groups(self, client):
        assert run(tg.find_groups(client, "person")) == []
        assert [g.title for g in run(tg.list_dialogs(client))] == ["Python Jobs", "Remote Jobs", "Cooking"]


class TestBotChats:
    GETMATCH = 1185216597

    def dialogs(self):
        return [dialog(-1001, "Python Jobs"), dialog(self.GETMATCH, "getmatch: бот с IT-вакансиями", bot=True, username="getmatch_bot"),
                dialog(42, "Anna Recruiter", bot=False)]

    def test_a_bot_chat_is_found_by_title_or_id_a_person_never(self):
        client = FakeClient(dialogs=self.dialogs())
        (g,) = run(tg.find_groups(client, "getmatch"))
        assert (g.chat_id, g.title, g.is_bot, g.username) == (self.GETMATCH, "getmatch: бот с IT-вакансиями", True, None)
        assert [x.chat_id for x in run(tg.find_groups(client, str(self.GETMATCH)))] == [self.GETMATCH]
        assert run(tg.find_groups(client, "anna")) == [] and run(tg.find_groups(client, "42")) == []

    def test_the_plain_listing_stays_groups_only(self):
        assert [g.chat_id for g in run(tg.list_dialogs(FakeClient(dialogs=self.dialogs())))] == [-1001]

    def test_a_bot_chat_is_read_but_never_marked_read_and_gets_no_link(self, factory):
        add_group(factory, self.GETMATCH, "getmatch", None)
        digest = "Senior Python Engineer [Remote] @ Acme, from 4000 $ gross. Stack: Python, Docker. Tasks: build APIs."
        button = SimpleNamespace(url="https://getmatch.ru/vacancies/1")
        message = msg(5, digest)
        message.buttons = [[button, SimpleNamespace(url=None)]]
        client = FakeClient({self.GETMATCH: [message]}, [self.dialogs()[1]])
        result = run(tg.scan(client, factory))
        assert (result.new, result.marked_read, client.acks) == (1, 0, [])
        (v,) = stored(factory)
        assert v.url is None and v.sender is None and v.contacts["links"] == ["https://getmatch.ru/vacancies/1"]

    def test_link_buttons_count_as_hidden_links(self):
        m = msg(1)
        m.buttons = [[SimpleNamespace(url="https://a.example/x")], [SimpleNamespace(url="https://b.example/y")]]
        assert tg._entity_urls(m) == ["https://a.example/x", "https://b.example/y"]
        assert tg._entity_urls(msg(2)) == []


class TestFindGroupsByName:
    """@username / t.me link lookups go to Telegram; plain text is a title search first."""

    def client(self, entity):
        c = FakeClient(dialogs=[dialog(-1001, "Python Jobs")])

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


class TestTgSource:
    def make(self, factory, client):
        return tg.TgSource(factory, lambda: client)

    def test_scan_connects_reads_and_disconnects(self, factory):
        add_group(factory)
        client = FakeClient({-1001: [msg(1)]})
        result = run(self.make(factory, client).scan())
        assert result.new == 1 and client.connected is False

    def test_scan_without_groups_or_folder_does_not_connect(self, factory):
        client = FakeClient()
        client.connect = None  # would blow up if called
        assert run(self.make(factory, client).scan()).groups == 0

    def test_a_configured_folder_is_read_even_before_any_group_is_stored(self, factory, monkeypatch):
        a = -1000000000001
        monkeypatch.setenv("TG_FOLDER", "Job")
        client = FakeClient({a: [msg(1)]}, [dialog(a)], folders=[folder("Job", [a])])
        result = run(self.make(factory, client).scan())
        assert (result.new_groups, result.new) == (1, 1)

    def test_not_logged_in_is_a_clear_error_and_disconnects(self, factory):
        add_group(factory)
        client = FakeClient({-1001: []}, authorized=False)
        with pytest.raises(tg.TgConfigError, match="tg-setup"):
            run(self.make(factory, client).scan())
        assert client.connected is False

    def test_add_group_stores_a_single_match(self, factory):
        client = FakeClient(dialogs=[dialog(-1001, "Python Jobs"), dialog(-1002, "Cooking")])
        added, found = run(self.make(factory, client).add_group("python"))
        assert added.chat_id == -1001 and len(found) == 1
        with factory() as s:
            assert [g.chat_id for g in db.tg_groups(s)] == [-1001]

    def test_add_group_with_several_matches_stores_nothing(self, factory):
        client = FakeClient(dialogs=[dialog(-1001, "Jobs A"), dialog(-1002, "Jobs B")])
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

    def test_max_age_days(self, monkeypatch):
        assert tg.max_age_days() == tg.DEFAULT_MAX_AGE_DAYS
        monkeypatch.setenv("TG_MAX_AGE_DAYS", "14")
        assert tg.max_age_days() == 14
        monkeypatch.setenv("TG_MAX_AGE_DAYS", "x")
        assert tg.max_age_days() == tg.DEFAULT_MAX_AGE_DAYS

    def test_mark_read_is_on_unless_switched_off(self, monkeypatch):
        assert tg.mark_read_enabled() is True
        for off in ("0", "false", "No", "off"):
            monkeypatch.setenv("TG_MARK_READ", off)
            assert tg.mark_read_enabled() is False

    def test_folder_name(self, monkeypatch):
        assert tg.folder_name() == ""
        monkeypatch.setenv("TG_FOLDER", " Job ")
        assert tg.folder_name() == "Job"
