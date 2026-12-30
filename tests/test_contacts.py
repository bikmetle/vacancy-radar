import datetime

import pytest
from sqlalchemy.orm import sessionmaker

from hh import messages
from hh import contacts, db

REAL_HTTP_GET = contacts.http_get  # taken before conftest takes the tests offline

SEARCH_HTML = """
<div class="result"><a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fhh.ru%2Femployer%2F5&rut=x">Ромашка - hh.ru</a></div>
<div class="result"><a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fwww.romashka-soft.ru%2Fabout%2F&rut=x">Ромашка Софт - о компании</a></div>
<div class="result"><a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Ft.me%2Fromashka_soft&rut=x">Ромашка Софт</a></div>
<div class="result"><a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Flinkedin.com%2Fcompany%2Fromashka&rut=x">Ромашка Софт | LinkedIn</a></div>
<div class="result"><a class="result__a" href="https://t.me/other_company">Totally other</a></div>
"""
HOME = """<html><body><h1>Ромашка Софт</h1>
<a href="/contacts">Контакты</a> <a href="/blog">Blog</a> <a href="https://vk.com/romashka_soft">VK</a>
<a href="https://vk.com/share.php?url=x">share</a>
<img src="logo@2x.png"></body></html>"""
CONTACTS_PAGE = """<html><body><h1>Контакты Ромашка Софт</h1>
<a href="mailto:hr@romashka-soft.ru?subject=cv">write</a>
<p>Тел.: 8 (495) 123-45-67, +7 912 345 67 89. Почта: info@romashka-soft.ru, sentry@abc.ingest.sentry.io</p>
<a href="tel:+74951234567">call</a><a href="https://t.me/romashka_hr">tg</a>
<script>var x = "fake@script.com"</script></body></html>"""


def fake_web(pages):
    calls = []

    def get(url, data=None):
        calls.append(url)
        return pages.get(url)
    get.calls = calls
    return get


WEB = {
    contacts.SEARCH_URL: SEARCH_HTML,
    "https://www.romashka-soft.ru/": HOME,
    "https://www.romashka-soft.ru/contacts": CONTACTS_PAGE,
}


NO_RESULTS = {contacts.SEARCH_URL: "<html>nothing</html>"}


class TestParsing:
    def test_search_results_decode_redirects_and_skip_junk(self):
        urls = [u for u, _ in contacts.search_results(SEARCH_HTML)]
        assert urls[:2] == ["https://hh.ru/employer/5", "https://www.romashka-soft.ru/about/"]
        assert "https://t.me/other_company" in urls

    def test_name_matching_ignores_legal_forms(self):
        assert contacts.name_tokens('ООО «Ромашка Софт»') == ["ромашка", "софт"]
        assert contacts.mentions_company("добро пожаловать в РОМАШКА софт", "ООО Ромашка Софт")
        assert not contacts.mentions_company("Ромашка", "ООО Ромашка Софт")
        assert not contacts.mentions_company("anything", "ООО")

    def test_extract_emails_phones_socials(self):
        emails, phones, socials = contacts.extract(CONTACTS_PAGE, "https://x.ru/contacts")
        assert emails == ["hr@romashka-soft.ru", "info@romashka-soft.ru"]  # no sentry, no script text
        assert phones == ["+74951234567", "+79123456789"]
        assert socials == {"telegram": ["https://t.me/romashka_hr"]}

    def test_extract_ignores_share_links_and_images(self):
        emails, phones, socials = contacts.extract(HOME, "https://x.ru/")
        assert emails == [] and socials == {"vk": ["https://vk.com/romashka_soft"]}

    def test_extract_ignores_a_sites_own_pages(self):
        html = '<a href="https://x.com/i/flow/login">x</a><a href="https://x.com/acme">x</a>'
        assert contacts.extract(html, "https://x.ru/")[2] == {"twitter": ["https://x.com/acme"]}

    def test_contact_page_links_same_site_best_first(self):
        html = '<a href="/about">About</a><a href="/contacts">x</a><a href="https://other.ru/contacts">o</a>'
        assert contacts.contact_page_links(html, "https://x.ru/") == ["https://x.ru/contacts", "https://x.ru/about"]


class TestFindContacts:
    def test_finds_site_and_contacts(self):
        result = contacts.find_contacts("ООО Ромашка Софт", fake_web(WEB))
        assert result.website == "https://www.romashka-soft.ru/"
        assert result.emails == ["hr@romashka-soft.ru", "info@romashka-soft.ru"]
        assert result.phones == ["+74951234567", "+79123456789"]
        assert result.socials["telegram"] == ["https://t.me/romashka_hr", "https://t.me/romashka_soft"]
        assert result.socials["vk"] == ["https://vk.com/romashka_soft"]
        assert result.socials["linkedin"] == ["https://linkedin.com/company/romashka"]
        assert "other_company" not in str(result.socials)  # title does not name the company

    def test_a_namesake_site_is_rejected(self):
        web = {**WEB, "https://www.romashka-soft.ru/": "<html>Совсем другая фирма</html>"}
        result = contacts.find_contacts("Ромашка Софт", fake_web(web))
        assert result.website == "" and result.emails == []
        assert result.socials["telegram"] == ["https://t.me/romashka_soft"]  # still named in the search

    def test_job_boards_are_never_the_site(self):
        get = fake_web({contacts.SEARCH_URL: SEARCH_HTML})
        contacts.find_contacts("Ромашка Софт", get)
        assert "https://hh.ru/" not in get.calls

    def test_search_down_is_not_the_same_as_nothing_found(self):
        assert contacts.find_contacts("Ромашка Софт", fake_web({})) is None
        result = contacts.find_contacts("Ромашка Софт", fake_web(NO_RESULTS))
        assert not result and result.lines() == []

    def test_a_crash_inside_is_swallowed(self):
        def boom(url, data=None):
            raise RuntimeError("boom")
        assert not contacts.find_contacts("Ромашка Софт", boom)

    def test_unusable_name_does_not_search(self):
        get = fake_web(WEB)
        assert not contacts.find_contacts("ООО", get) and get.calls == []

    def test_lines(self):
        lines = contacts.find_contacts("Ромашка Софт", fake_web(WEB)).lines()
        assert lines[0] == "site: https://www.romashka-soft.ru/"
        assert lines[1] == "email: hr@romashka-soft.ru, info@romashka-soft.ru"
        assert lines[2] == "phone: +74951234567, +79123456789"


@pytest.fixture
def factory():
    engine = db.make_engine("sqlite://")
    db.init_db(engine)
    return sessionmaker(engine, expire_on_commit=False)


def add(factory, vid=1, **over):
    data = {"id": vid, "url": f"https://hh.ru/vacancy/{vid}", "title": "t", "employer_id": 5,
            "employer_name": "ООО Ромашка Софт"}
    with factory() as s:
        db.upsert_vacancy(s, {**data, **over})
        s.commit()


class TestForVacancy:
    def test_searches_once_per_employer(self, factory):
        add(factory, 1)
        add(factory, 2)
        get = fake_web(WEB)
        first = contacts.contacts_for_vacancy(factory, 1, get)
        n = len(get.calls)
        second = contacts.contacts_for_vacancy(factory, 2, get)
        assert first.emails == second.emails and len(get.calls) == n  # second came from the cache

    def test_empty_result_is_cached_but_retried_sooner(self, factory):
        add(factory)
        get = fake_web(NO_RESULTS)
        assert not contacts.contacts_for_vacancy(factory, 1, get)
        n = len(get.calls)
        contacts.contacts_for_vacancy(factory, 1, get)
        assert len(get.calls) == n
        with factory() as s:
            s.get(db.CompanyContacts, "hh:5").searched_at = db.utcnow() - contacts.CACHE_EMPTY - datetime.timedelta(minutes=1)
            s.commit()
        contacts.contacts_for_vacancy(factory, 1, get)
        assert len(get.calls) > n

    def test_a_failed_search_is_not_cached(self, factory):
        add(factory)
        assert contacts.contacts_for_vacancy(factory, 1, fake_web({})) is None
        with factory() as s:
            assert db.get_company_contacts(s, "hh:5") is None
        assert contacts.contacts_for_vacancy(factory, 1, fake_web(WEB)).website

    def test_stale_found_result_is_refreshed(self, factory):
        add(factory)
        get = fake_web(WEB)
        contacts.contacts_for_vacancy(factory, 1, get)
        with factory() as s:
            s.get(db.CompanyContacts, "hh:5").searched_at = db.utcnow() - datetime.timedelta(days=31)
            s.commit()
        n = len(get.calls)
        contacts.contacts_for_vacancy(factory, 1, get)
        assert len(get.calls) > n

    def test_no_employer_name_or_switched_off(self, factory, monkeypatch):
        add(factory, 1, employer_id=None, employer_name=None)
        assert contacts.contacts_for_vacancy(factory, 1, fake_web(WEB)) is None
        add(factory, 2)
        monkeypatch.setenv("HH_FIND_CONTACTS", "0")
        assert contacts.contacts_for_vacancy(factory, 2, fake_web(WEB)) is None

    def test_employer_without_id_is_keyed_by_name(self, factory):
        add(factory, 1, employer_id=None)
        contacts.contacts_for_vacancy(factory, 1, fake_web(WEB))
        with factory() as s:
            assert s.get(db.CompanyContacts, "name:ооо ромашка софт") is not None


class TestInMessage:
    def vacancy(self, factory):
        add(factory, 1, url="https://hh.ru/vacancy/1")
        with factory() as s:
            return s.get(db.Vacancy, 1)

    def test_block_sits_before_the_link(self, factory):
        found = contacts.find_contacts("Ромашка Софт", fake_web(WEB))
        text = messages.format_match(self.vacancy(factory), found)
        assert "Company contacts:\nsite: https://www.romashka-soft.ru/" in text
        assert text.index("Company contacts") < text.index("https://hh.ru/vacancy/1")
        assert text.endswith("https://hh.ru/vacancy/1")

    def test_nothing_found_and_switched_off(self, factory):
        v = self.vacancy(factory)
        assert "Company contacts: nothing found online" in messages.format_match(v, contacts.Contacts())
        assert "Company contacts" not in messages.format_match(v, None)


class TestForTelegramVacancy:
    def add_post(self, factory, company):
        with factory() as s:
            v = db.add_tg_vacancy(s, -1001, 1, "text", "h1")
            v.employer_name = company
            s.commit()

    def test_searches_by_the_company_name_the_llm_read(self, factory):
        self.add_post(factory, "ООО Ромашка Софт")
        found = contacts.contacts_for_tg_vacancy(factory, 1, fake_web(WEB))
        assert found.website and found.emails
        with factory() as s:
            assert db.get_company_contacts(s, "name:ооо ромашка софт") is not None

    def test_no_company_means_no_search(self, factory):
        self.add_post(factory, None)
        get = fake_web(WEB)
        assert contacts.contacts_for_tg_vacancy(factory, 1, get) is None and get.calls == []

    def test_disabled(self, factory, monkeypatch):
        self.add_post(factory, "Acme")
        monkeypatch.setenv("HH_FIND_CONTACTS", "0")
        assert contacts.contacts_for_tg_vacancy(factory, 1) is None

    def test_cache_is_shared_with_an_hh_vacancy_of_the_same_name(self, factory):
        add(factory, 1, employer_id=None)         # hh vacancy without an employer id is cached by name
        get = fake_web(WEB)
        contacts.contacts_for_vacancy(factory, 1, get)
        n = len(get.calls)
        self.add_post(factory, "ООО Ромашка Софт")
        contacts.contacts_for_tg_vacancy(factory, 1, get)
        assert len(get.calls) == n


class TestDecodeBody:
    TEXT = "Вакансия: разработчик"

    def test_no_charset_means_utf8_not_latin1(self):
        assert contacts.decode_body(self.TEXT.encode("utf-8"), "text/html") == self.TEXT
        assert contacts.decode_body(self.TEXT.encode("utf-8")) == self.TEXT

    def test_declared_charset_wins(self):
        assert contacts.decode_body(self.TEXT.encode("cp1251"), "text/html; charset=windows-1251") == self.TEXT
        assert contacts.decode_body(self.TEXT.encode("utf-8"), 'text/html; charset="UTF-8"') == self.TEXT

    def test_undeclared_cp1251_is_recognised_and_garbage_does_not_raise(self):
        assert contacts.decode_body(self.TEXT.encode("cp1251"), "text/html") == self.TEXT
        assert contacts.decode_body(b"\xff\xfe\x98", "text/html; charset=nonsense")


class TestSearchRequest:
    """`http_get` for the search form, with and without SEARCH_DOH_URL."""

    class Answer:
        status_code, headers, content = 200, {"content-type": "text/html; charset=utf-8"}, b"<html>ok</html>"

    def test_looks_the_address_up_over_https_when_set(self, monkeypatch):
        calls = []
        monkeypatch.setenv("SEARCH_DOH_URL", "https://dns.example/dns-query")
        monkeypatch.setattr(contacts.curl_requests, "post",
                            lambda url, **kw: calls.append((url, kw)) or self.Answer())
        assert REAL_HTTP_GET(contacts.SEARCH_URL, {"q": "x"}) == "<html>ok</html>"
        url, kwargs = calls[0]
        assert url == contacts.SEARCH_URL and kwargs["data"] == {"q": "x"}
        assert kwargs["curl_options"] == {contacts.CurlOpt.DOH_URL: "https://dns.example/dns-query"}

    def test_a_refused_search_is_a_failure(self, monkeypatch):
        answer = self.Answer()
        answer.status_code = 202  # DuckDuckGo's "are you a robot" page
        monkeypatch.setenv("SEARCH_DOH_URL", "https://dns.example/dns-query")
        monkeypatch.setattr(contacts.curl_requests, "post", lambda url, **kw: answer)
        assert REAL_HTTP_GET(contacts.SEARCH_URL, {"q": "x"}) is None
