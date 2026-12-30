"""Find public contacts of a company on the internet.

    company name  ->  web search for its site  ->  site + its contact pages  ->  emails, phones, socials

No API key needed: the search is DuckDuckGo's HTML page, the rest is plain HTTP. A site is
accepted only when its home page mentions the company name, so a namesake is not reported.
Results are cached per employer in the database (`db.CompanyContacts`), so a company with
many vacancies is searched once. Everything here is best effort: a failure gives an empty
result (or none at all), never an exception, so sending vacancies to Telegram is never blocked by it.
A search that did not answer is not cached, so the company is searched again next time.

`HH_FIND_CONTACTS=0` turns the whole thing off. `SEARCH_DOH_URL` (a DNS-over-HTTPS server) is for
networks whose DNS does not give the search engine's real address: the search request then looks
it up there instead.
"""
import logging
import os
import re
from dataclasses import asdict, dataclass, field
from datetime import timedelta
from urllib.parse import parse_qs, unquote, urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from curl_cffi import CurlOpt
from curl_cffi import requests as curl_requests

from . import db
from .config import env_flag

log = logging.getLogger(__name__)

SEARCH_URL = "https://html.duckduckgo.com/html/"
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64; rv:130.0) Gecko/20100101 Firefox/130.0"
TIMEOUT = 10  # seconds per request
MAX_BYTES = 1_500_000  # a page larger than this is cut
MAX_SITE_CANDIDATES = 4  # search results tried as the company site
MAX_SUBPAGES = 3  # contact / about pages read besides the home page
MAX_PER_KIND = 5  # emails, phones, ... shown per company
CACHE_FOUND = timedelta(days=30)
CACHE_EMPTY = timedelta(days=2)  # found nothing: try again sooner

# Results from these are never "the company's own site" (job boards, directories, maps, ...).
NOT_A_COMPANY_SITE = (
    "hh.ru", "hh.kz", "rabota.ru", "superjob.ru", "career.habr.com", "habr.com", "linkedin.com",
    "glassdoor.com", "indeed.com", "avito.ru", "trudvsem.ru", "geekjob.ru", "getmatch.ru",
    "yandex.ru", "ya.ru", "google.com", "2gis.ru", "zoon.ru", "yell.ru", "flamp.ru",
    "rusprofile.ru", "list-org.com", "checko.ru", "sbis.ru", "kontur.ru", "focus.kontur.ru",
    "e-xecutive.ru", "otzovik.com", "irecommend.ru", "dreamjob.ru", "wikipedia.org",
    "youtube.com", "dzen.ru", "duckduckgo.com", "bing.com", "mail.ru", "pikabu.ru", "vc.ru",
    "facebook.com", "instagram.com", "vk.com", "ok.ru", "t.me", "twitter.com", "x.com",
)
# Social profiles worth reporting: (kind, host suffix, must the path start with ...)
SOCIALS = (
    ("telegram", ("t.me", "telegram.me"), None),
    ("vk", ("vk.com",), None),
    ("linkedin", ("linkedin.com",), "/company"),
    ("github", ("github.com",), None),
    ("youtube", ("youtube.com",), None),
    ("facebook", ("facebook.com",), None),
    ("instagram", ("instagram.com",), None),
    ("twitter", ("twitter.com", "x.com"), None),
)
CONTACT_PAGE_HINTS = ("contact", "контакт", "about", "о-компании", "о компании", "о нас", "o-nas",
                      "связ", "rekvizit", "реквизит", "team", "карьер", "career", "vacanc", "jobs")
LEGAL_FORMS = re.compile(r"\b(ооо|оао|зао|пао|ао|ип|нко|llc|ltd|inc|gmbh|corp|co|company|group|компания|группа)\b",
                         re.IGNORECASE)

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
PHONE_RE = re.compile(r"(?<![\w/])(?:\+7|8|\+\d{1,3})[\s\-(]*\d{3}[\s\-)]*\d{3}[\s\-]*\d{2}[\s\-]*\d{2}(?!\d)")
JUNK_EMAIL = re.compile(r"\.(png|jpe?g|gif|svg|webp|css|js)$|^(sentry|example|your|name|user|email)@|"
                        r"@(example\.|sentry|domain\.)", re.IGNORECASE)


@dataclass
class Contacts:
    website: str = ""
    emails: list = field(default_factory=list)
    phones: list = field(default_factory=list)
    socials: dict = field(default_factory=dict)  # kind -> [url, ...]
    pages: list = field(default_factory=list)  # pages the data was read from

    def __bool__(self):
        return bool(self.website or self.emails or self.phones or self.socials)

    def lines(self):
        """Lines for a Telegram message; empty when nothing was found."""
        out = []
        if self.website:
            out.append(f"site: {self.website}")
        if self.emails:
            out.append("email: " + ", ".join(self.emails[:MAX_PER_KIND]))
        if self.phones:
            out.append("phone: " + ", ".join(self.phones[:MAX_PER_KIND]))
        for kind, urls in self.socials.items():
            out.append(f"{kind}: " + ", ".join(urls[:MAX_PER_KIND]))
        return out

    @classmethod
    def from_dict(cls, data):
        data = data or {}
        return cls(**{k: data[k] for k in ("website", "emails", "phones", "socials", "pages") if k in data})


# --- HTTP -------------------------------------------------------------------

def http_get(url, data=None):
    """Page text, or None on any failure. `data` makes it a POST (the search form)."""
    if urlparse(url).scheme not in ("http", "https"):
        return None
    headers = {"User-Agent": USER_AGENT, "Accept-Language": "ru,en;q=0.8"}
    doh_url = os.getenv("SEARCH_DOH_URL", "").strip()
    try:
        if data and doh_url:  # curl can look the address up over HTTPS; requests cannot
            r = curl_requests.post(url, data=data, timeout=TIMEOUT, headers=headers,
                                   curl_options={CurlOpt.DOH_URL: doh_url})
            body = r.content[:MAX_BYTES]
        else:
            r = requests.request("POST" if data else "GET", url, data=data, timeout=TIMEOUT, stream=True,
                                 headers=headers)
            body = r.raw.read(MAX_BYTES, decode_content=True)
        if r.status_code != 200:
            log.info("could not fetch %s: status %s", url, r.status_code)
            return None
        return decode_body(body, r.headers.get("content-type", ""))
    except Exception as e:  # network, TLS, decoding: all mean "no page"
        log.info("could not fetch %s: %s", url, e)
        return None


def decode_body(body, content_type=""):
    """Page bytes -> text. The charset the server declares wins; without one the page is UTF-8, else Windows-1251.

    (`requests` would assume ISO-8859-1 for a `text/html` answer without a charset, which garbles Russian pages.)
    """
    declared = re.search(r"charset=[\"']?([\w-]+)", content_type, re.IGNORECASE)
    for encoding in ([declared.group(1)] if declared else []) + ["utf-8", "cp1251"]:
        try:
            return body.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return body.decode("utf-8", errors="replace")


# --- parsing ----------------------------------------------------------------

def _host(url):
    host = (urlparse(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def _host_is(host, domains):
    return any(host == d or host.endswith("." + d) for d in domains)


def search_results(html):
    """[(url, title)] from a DuckDuckGo HTML results page."""
    out = []
    for a in BeautifulSoup(html or "", "html.parser").select("a.result__a"):
        href = a.get("href", "")
        if "uddg=" in href:  # redirect link: the real address is in the `uddg` parameter
            href = unquote(parse_qs(urlparse(href).query).get("uddg", [""])[0])
        elif href.startswith("//"):
            href = "https:" + href
        if href.startswith("http"):
            out.append((href, a.get_text(" ", strip=True)))
    return out


def name_tokens(name):
    """Distinctive lowercase words of a company name ('ООО «Ромашка Софт»' -> ['ромашка', 'софт'])."""
    words = re.findall(r"[\w]+", LEGAL_FORMS.sub(" ", (name or "").lower()))
    return [w for w in words if len(w) > 1]


def mentions_company(text, name):
    """Does the page text contain the company name (all its words, in any order)?"""
    tokens = name_tokens(name)
    text = (text or "").lower()
    return bool(tokens) and all(t in text for t in tokens)


def normalize_phone(raw):
    digits = re.sub(r"\D", "", raw)
    if len(digits) == 11 and digits[0] in "78":
        return "+7" + digits[1:]
    return "+" + digits if raw.strip().startswith("+") else digits


def extract(html, base_url):
    """Emails, phones and social links found on one page."""
    soup = BeautifulSoup(html or "", "html.parser")
    emails, phones, socials = [], [], {}

    def add(items, value):
        if value and value not in items:
            items.append(value)

    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if href.lower().startswith("mailto:"):
            for e in EMAIL_RE.findall(unquote(href[7:])):
                add(emails, e.lower())
        elif href.lower().startswith("tel:"):
            digits = re.sub(r"\D", "", href[4:])
            if 10 <= len(digits) <= 15:
                add(phones, normalize_phone(href[4:].replace("tel:", "")))
        else:
            url = urljoin(base_url, href)
            host, path = _host(url), urlparse(url).path
            for kind, hosts, prefix in SOCIALS:
                if _host_is(host, hosts) and path.strip("/") and (not prefix or path.startswith(prefix)) \
                        and not re.match(r"/(share|intent|sharer|login|i/)", path):
                    add(socials.setdefault(kind, []), url.split("?")[0].rstrip("/"))

    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    text = soup.get_text(" ")
    for e in EMAIL_RE.findall(text):
        add(emails, e.lower())
    for p in PHONE_RE.findall(text):
        add(phones, normalize_phone(p))
    emails = [e for e in emails if not JUNK_EMAIL.search(e)]
    return emails, phones, socials


def contact_page_links(html, base_url):
    """Same-site links that look like contact / about pages, best first."""
    host = _host(base_url)
    found = []
    for a in BeautifulSoup(html or "", "html.parser").find_all("a", href=True):
        url = urljoin(base_url, a["href"]).split("#")[0]
        label = (a["href"] + " " + a.get_text(" ", strip=True)).lower()
        if _host(url) == host and urlparse(url).scheme in ("http", "https") and url != base_url \
                and any(h in label for h in CONTACT_PAGE_HINTS) and url not in found:
            found.append(url)
    found.sort(key=lambda u: 0 if re.search(r"contact|контакт", u.lower()) else 1)
    return found


# --- the search -------------------------------------------------------------

def find_contacts(name, get=None):
    """Contacts of the company called `name`. Never raises.

    Empty Contacts when nothing is found; None when the search itself did not answer.
    """
    get = get or http_get
    contacts = Contacts()
    if not name_tokens(name):
        return contacts
    try:
        page = get(SEARCH_URL, {"q": f"{name} официальный сайт контакты"})
        if page is None:
            return None
        results = search_results(page)
        _read_site(name, results, contacts, get)
        _add_social_results(name, results, contacts)
    except Exception:
        log.exception("contact search for %r failed", name)
    for items in (contacts.emails, contacts.phones):
        del items[MAX_PER_KIND:]
    return contacts


def _read_site(name, results, contacts, get):
    candidates = [u for u, _ in results if not _host_is(_host(u), NOT_A_COMPANY_SITE)]
    seen_hosts = []
    for url in candidates:
        host = _host(url)
        if host in seen_hosts:
            continue
        seen_hosts.append(host)
        if len(seen_hosts) > MAX_SITE_CANDIDATES:
            break
        home = f"{urlparse(url).scheme}://{urlparse(url).netloc}/"
        html = get(home)
        if not html or not mentions_company(BeautifulSoup(html, "html.parser").get_text(" "), name):
            continue
        contacts.website = home
        pages = [(home, html)] + [(u, get(u)) for u in contact_page_links(html, home)[:MAX_SUBPAGES]]
        for page_url, page in pages:
            if not page:
                continue
            emails, phones, socials = extract(page, page_url)
            contacts.pages.append(page_url)
            contacts.emails += [e for e in emails if e not in contacts.emails]
            contacts.phones += [p for p in phones if p not in contacts.phones]
            for kind, urls in socials.items():
                have = contacts.socials.setdefault(kind, [])
                have += [u for u in urls if u not in have]
        return


def _add_social_results(name, results, contacts):
    """A search hit on a social network counts when its title names the company."""
    for url, title in results:
        host, path = _host(url), urlparse(url).path
        if not mentions_company(title, name):
            continue
        for kind, hosts, prefix in SOCIALS:
            if _host_is(host, hosts) and path.strip("/") and (not prefix or path.startswith(prefix)):
                have = contacts.socials.setdefault(kind, [])
                clean = url.split("?")[0].rstrip("/")
                if clean not in have:
                    have.append(clean)


# --- per vacancy, cached ----------------------------------------------------

def enabled():
    return env_flag("HH_FIND_CONTACTS")


def employer_key(vacancy):
    if vacancy.employer_id:
        return f"hh:{vacancy.employer_id}"
    return f"name:{(vacancy.employer_name or '').strip().lower()}" if vacancy.employer_name else None


def contacts_for_company(session_factory, key, name, get=None):
    """Contacts of the company `name`, from the cache (under `key`) or searched now (blocking).

    None if disabled or the search did not answer.
    """
    if not enabled() or not key or not name:
        return None
    with session_factory() as session:
        cached = db.get_company_contacts(session, key)
        if cached is not None:
            age = db.utcnow() - cached.searched_at
            if age < (CACHE_FOUND if cached.data else CACHE_EMPTY):
                return Contacts.from_dict(cached.data)

    contacts = find_contacts(name, get)
    if contacts is None:
        return None
    with session_factory() as session:
        db.save_company_contacts(session, key, name, asdict(contacts) if contacts else None)
        session.commit()
    return contacts


def contacts_for_vacancy(session_factory, vacancy_id, get=None):
    """Contacts of the vacancy's company, from the cache or searched now (blocking). None if disabled."""
    if not enabled():
        return None
    with session_factory() as session:
        vacancy = session.get(db.Vacancy, int(vacancy_id))
        key, name = (employer_key(vacancy), vacancy.employer_name) if vacancy else (None, None)
    return contacts_for_company(session_factory, key, name, get)


def contacts_for_tg_vacancy(session_factory, vacancy_id, get=None):
    """Same for a Telegram vacancy; the company name is the one the LLM read from the post (None if it named none)."""
    if not enabled():
        return None
    with session_factory() as session:
        vacancy = session.get(db.TgVacancy, int(vacancy_id))
        name = (vacancy.employer_name or "").strip() if vacancy else ""
    return contacts_for_company(session_factory, f"name:{name.lower()}", name, get) if name else None
