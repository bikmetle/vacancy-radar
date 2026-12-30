"""SQLite storage (SQLAlchemy) for tracking vacancies through the pipeline:

    scraped  ->  matched against the CV  ->  sent to Telegram  ->  applied

One row per hh.ru, Habr Career, founditgulf or bayt vacancy (`Vacancy`; Habr ids are >= 1e9, bayt ids >= 2e9 and
founditgulf ids negative, so they cannot clash).
Re-scraping a vacancy refreshes the scraped fields only; the
match / Telegram / application fields are never overwritten by it.

Typical use:

    init_db()
    with Session() as session:
        upsert_vacancy(session, hh.get_vacancy(vacancy_id), search_query="python developer")
        session.commit()

        for v in pending_match(session):          # not evaluated against the CV yet
            set_match(session, v.id, is_matching=True, reason="...", score=80, model="gpt-5-mini")
        for v in unsent_matches(session):         # matching, but not in Telegram yet
            ...send...
            mark_sent(session, v.id)
        session.commit()

Vacancies found in Telegram groups follow the same path in their own tables: `TgGroup` lists the
groups to read, `TgVacancy` holds one message each (see hh/tg.py), with the same match / sent fields
and the helpers `pending_tg_vacancy_check` / `set_tg_vacancy_check` (is it a vacancy?),
`pending_tg_match` / `set_tg_match` (does it fit the CV?), `unsent_tg_matches`, `mark_tg_sent`.

All datetimes are stored as naive UTC (SQLite has no time zones).
"""
import os
from datetime import datetime, timezone

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    and_,
    create_engine,
    func,
    or_,
    select,
    update,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

from .config import PROJECT_ROOT

DEFAULT_DB_URL = f"sqlite:///{PROJECT_ROOT / 'vacancies.db'}"


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def to_utc_naive(value):
    """Aware datetime -> naive UTC; naive values and None pass through."""
    if value is not None and value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


class Base(DeclarativeBase):
    pass


class Vacancy(Base):
    __tablename__ = "vacancies"

    # --- identity ---------------------------------------------------------
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)  # the site's vacancy id; -id for founditgulf, 2e9 + id for bayt
    url: Mapped[str] = mapped_column(String)

    # --- scraped from the site -------------------------------------------
    title: Mapped[str | None] = mapped_column(String)
    description: Mapped[str | None] = mapped_column(Text)  # plain text
    employer_id: Mapped[int | None] = mapped_column(Integer)
    employer_name: Mapped[str | None] = mapped_column(String)
    area: Mapped[str | None] = mapped_column(String)  # city
    address: Mapped[str | None] = mapped_column(String)
    salary_from: Mapped[int | None] = mapped_column(Integer)
    salary_to: Mapped[int | None] = mapped_column(Integer)
    salary_currency: Mapped[str | None] = mapped_column(String(8))
    salary_period: Mapped[str | None] = mapped_column(String(16))  # MONTH, YEAR, ...
    salary_gross: Mapped[bool | None] = mapped_column(Boolean)  # True = before tax, False = net, None = unknown
    experience: Mapped[str | None] = mapped_column(String)  # e.g. "3–6 лет"
    employment_type: Mapped[list | None] = mapped_column(JSON)  # ["FULL_TIME"]
    work_formats: Mapped[list | None] = mapped_column(JSON)  # ["REMOTE", "HYBRID"]
    key_skills: Mapped[list | None] = mapped_column(JSON)
    contacts: Mapped[dict | None] = mapped_column(JSON)  # hh: recruiter name / email / phones; founditgulf: apply_url
    published_at: Mapped[datetime | None] = mapped_column(DateTime)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime)
    search_query: Mapped[str | None] = mapped_column(String)  # query that first found it

    first_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    # --- CV matching (is_matching IS NULL  =>  not evaluated yet) ----------
    is_matching: Mapped[bool | None] = mapped_column(Boolean)
    match_reason: Mapped[str | None] = mapped_column(Text)
    match_score: Mapped[int | None] = mapped_column(Integer)  # 0-100
    matched_at: Mapped[datetime | None] = mapped_column(DateTime)
    matched_by: Mapped[str | None] = mapped_column(String)  # model name / "manual"

    # --- Telegram (sent == seen) -------------------------------------------
    sent_to_tg: Mapped[bool] = mapped_column(Boolean, default=False)
    sent_to_tg_at: Mapped[datetime | None] = mapped_column(DateTime)

    # --- application -------------------------------------------------------
    applied: Mapped[bool] = mapped_column(Boolean, default=False)
    applied_at: Mapped[datetime | None] = mapped_column(DateTime)
    cover_letter: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        Index("ix_vacancies_is_matching", "is_matching"),
        Index("ix_vacancies_sent_to_tg", "sent_to_tg"),
        Index("ix_vacancies_published_at", "published_at"),
        Index("ix_vacancies_employer_id", "employer_id"),
    )

    def __repr__(self):
        return f"<Vacancy {self.id} {self.title!r} match={self.is_matching} sent={self.sent_to_tg}>"


class CompanyContacts(Base):
    """Contacts found on the internet for an employer (see hh/contacts.py); `data` None = found nothing."""
    __tablename__ = "company_contacts"

    key: Mapped[str] = mapped_column(String, primary_key=True)  # "hh:<employer id>" or "name:<name>"
    name: Mapped[str | None] = mapped_column(String)
    data: Mapped[dict | None] = mapped_column(JSON)
    searched_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class TgGroup(Base):
    """A Telegram group / channel the owner's account is a member of, searched for vacancies."""
    __tablename__ = "tg_groups"

    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)  # Telethon "marked" id
    title: Mapped[str | None] = mapped_column(String)
    username: Mapped[str | None] = mapped_column(String)  # public @name, if any
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    last_message_id: Mapped[int | None] = mapped_column(Integer)  # newest message already read; None = never scanned
    added_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_scanned_at: Mapped[datetime | None] = mapped_column(DateTime)


class TgVacancy(Base):
    """A message from a Telegram group that may be a vacancy; goes through the same pipeline as `Vacancy`.

    Two LLM steps, each leaving NULL until it ran:  `is_vacancy` (is this message a job offer at
    all? the same step reads `title` and `employer_name`), then `is_matching` (does it fit the CV?;
    only asked for vacancies). `contacts` are the ones found in the post itself; `linked_text` is
    the text of the page the post links to for the description (teletype.in, telegra.ph), if any.
    """
    __tablename__ = "tg_vacancies"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    chat_id: Mapped[int] = mapped_column(BigInteger)
    message_id: Mapped[int] = mapped_column(Integer)
    chat_title: Mapped[str | None] = mapped_column(String)
    url: Mapped[str | None] = mapped_column(String)  # t.me link to the message, if it has one
    text: Mapped[str] = mapped_column(Text)
    text_hash: Mapped[str] = mapped_column(String(40))  # the same post in several groups is stored once
    sender: Mapped[str | None] = mapped_column(String)  # "@username" or a name; None for channel posts
    posted_at: Mapped[datetime | None] = mapped_column(DateTime)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    contacts: Mapped[dict | None] = mapped_column(JSON)  # {"handles": [...], "emails": [...], "phones": [...]}
    linked_text: Mapped[str | None] = mapped_column(Text)  # description read from a linked page, with its address

    # --- step 1: is it a vacancy? (is_vacancy IS NULL  =>  not checked yet) ---------
    is_vacancy: Mapped[bool | None] = mapped_column(Boolean)
    title: Mapped[str | None] = mapped_column(String)
    employer_name: Mapped[str | None] = mapped_column(String)

    # --- step 2: does it match the CV? (only for vacancies; NULL  =>  not checked yet) -------
    is_matching: Mapped[bool | None] = mapped_column(Boolean)
    match_reason: Mapped[str | None] = mapped_column(Text)  # step 1 leaves its reason here until step 2 replaces it
    match_score: Mapped[int | None] = mapped_column(Integer)
    matched_at: Mapped[datetime | None] = mapped_column(DateTime)
    matched_by: Mapped[str | None] = mapped_column(String)

    # --- Telegram (sent == seen) -------------------------------------------------
    sent_to_tg: Mapped[bool] = mapped_column(Boolean, default=False)
    sent_to_tg_at: Mapped[datetime | None] = mapped_column(DateTime)

    __table_args__ = (
        UniqueConstraint("chat_id", "message_id", name="uq_tg_vacancies_message"),
        Index("ix_tg_vacancies_is_vacancy", "is_vacancy"),
        Index("ix_tg_vacancies_is_matching", "is_matching"),
        Index("ix_tg_vacancies_sent_to_tg", "sent_to_tg"),
        Index("ix_tg_vacancies_text_hash", "text_hash"),
    )

    def __repr__(self):
        return f"<TgVacancy {self.chat_id}/{self.message_id} {self.title!r} match={self.is_matching}>"


class State(Base):
    """Small values kept between runs, e.g. where `review` stopped."""
    __tablename__ = "state"

    key: Mapped[str] = mapped_column(String, primary_key=True)
    value: Mapped[str] = mapped_column(Text)


# Columns a re-scrape may overwrite. Everything else (match/tg/applied state, first_seen_at,
# search_query) belongs to the pipeline and is left alone.
SCRAPED_FIELDS = (
    "url", "title", "description", "employer_id", "employer_name", "area", "address",
    "salary_from", "salary_to", "salary_currency", "salary_period", "salary_gross",
    "experience", "employment_type", "work_formats", "key_skills", "contacts",
    "published_at", "expires_at",
)


def make_engine(url=None):
    return create_engine(url or os.getenv("HH_DB_URL") or DEFAULT_DB_URL)


engine = make_engine()
Session = sessionmaker(engine, expire_on_commit=False)


def init_db(bind=None):
    """Create the tables if they do not exist yet."""
    Base.metadata.create_all(bind or engine)


# ---------------------------------------------------------------------------
# Writes. These flush but do not commit: the caller owns the transaction.
# ---------------------------------------------------------------------------

def upsert_vacancy(session, data, search_query=None):
    """Insert a scraped vacancy, or refresh its scraped fields. Returns (vacancy, created).

    `data` is the dict from `HH.get_vacancy()`; it must contain "id".
    """
    now = utcnow()
    values = {k: data[k] for k in SCRAPED_FIELDS if k in data}
    for key in ("published_at", "expires_at"):
        values[key] = to_utc_naive(values.get(key))

    vacancy = session.get(Vacancy, int(data["id"]))
    if vacancy is None:
        vacancy = Vacancy(
            id=int(data["id"]), search_query=search_query, first_seen_at=now, last_seen_at=now,
            **values,
        )
        session.add(vacancy)
        created = True
    else:
        for key, value in values.items():
            setattr(vacancy, key, value)
        vacancy.last_seen_at = now
        created = False
    session.flush()
    return vacancy, created


def touch_seen(session, vacancy_ids):
    """Record that these vacancies showed up in a search again (refreshes last_seen_at)."""
    vacancy_ids = [int(i) for i in vacancy_ids]
    if vacancy_ids:
        session.execute(
            update(Vacancy).where(Vacancy.id.in_(vacancy_ids)).values(last_seen_at=utcnow())
        )
        session.flush()


def _require(session, table, row_id, label):
    row = session.get(table, int(row_id))
    if row is None:
        raise KeyError(f"{label} {row_id} is not in the database")
    return row


def _set_verdict(session, row, is_matching, reason, score, model):
    row.is_matching = bool(is_matching)
    row.match_reason = reason
    row.match_score = score
    row.matched_by = model
    row.matched_at = utcnow()
    session.flush()
    return row


def _set_sent(session, row):
    row.sent_to_tg = True
    row.sent_to_tg_at = utcnow()
    session.flush()
    return row


def set_match(session, vacancy_id, is_matching, reason=None, score=None, model=None):
    """Record the CV-match verdict for a vacancy."""
    vacancy = _require(session, Vacancy, vacancy_id, "vacancy")
    return _set_verdict(session, vacancy, is_matching, reason, score, model)


def save_company_contacts(session, key, name, data):
    """Remember what the contact search found (`data` None = nothing) and when."""
    row = session.get(CompanyContacts, key)
    if row is None:
        row = CompanyContacts(key=key)
        session.add(row)
    row.name, row.data, row.searched_at = name, data, utcnow()
    session.flush()
    return row


def set_state(session, key, value):
    """Remember `value` under `key`; None forgets it."""
    row = session.get(State, key)
    if value is None:
        if row is not None:
            session.delete(row)
    elif row is None:
        session.add(State(key=key, value=value))
    else:
        row.value = value
    session.flush()


def mark_sent(session, vacancy_id):
    """Mark a vacancy as sent to Telegram (i.e. seen)."""
    return _set_sent(session, _require(session, Vacancy, vacancy_id, "vacancy"))


def mark_applied(session, vacancy_id, cover_letter=None):
    vacancy = _require(session, Vacancy, vacancy_id, "vacancy")
    vacancy.applied = True
    vacancy.applied_at = utcnow()
    vacancy.cover_letter = cover_letter
    session.flush()
    return vacancy


def upsert_tg_group(session, chat_id, title=None, username=None):
    """Add a group to search (or refresh its name and re-enable it). Returns (group, created)."""
    group = session.get(TgGroup, int(chat_id))
    created = group is None
    if created:
        group = TgGroup(chat_id=int(chat_id), added_at=utcnow())
        session.add(group)
    group.title, group.username, group.enabled = title, username, True
    session.flush()
    return group, created


def disable_tg_group(session, chat_id):
    """Stop searching a group but keep its row, so a Telegram folder sync does not bring it back.

    Vacancies already stored from it stay. Returns False if the group is unknown.
    """
    group = session.get(TgGroup, int(chat_id))
    if group is None:
        return False
    group.enabled = False
    session.flush()
    return True


def add_tg_vacancy(session, chat_id, message_id, text, text_hash, **fields):
    """Store a group message as a candidate vacancy. Returns None if it is already there."""
    if session.scalar(select(TgVacancy.id).where(TgVacancy.chat_id == int(chat_id),
                                                 TgVacancy.message_id == int(message_id))) is not None:
        return None
    vacancy = TgVacancy(chat_id=int(chat_id), message_id=int(message_id), text=text, text_hash=text_hash, **fields)
    session.add(vacancy)
    session.flush()
    return vacancy


def set_tg_vacancy_check(session, vacancy_id, is_vacancy, title=None, employer_name=None, reason=None, model=None):
    """Step 1: record whether a Telegram message is a vacancy, with the title / company read from it."""
    vacancy = _require(session, TgVacancy, vacancy_id, "telegram vacancy")
    vacancy.is_vacancy = bool(is_vacancy)
    vacancy.title = title or None
    vacancy.employer_name = employer_name or None
    vacancy.match_reason = reason or None
    vacancy.matched_by = model
    session.flush()
    return vacancy


def set_tg_match(session, vacancy_id, is_matching, reason=None, score=None, model=None):
    """Step 2: record the CV-match verdict for a Telegram vacancy."""
    vacancy = _require(session, TgVacancy, vacancy_id, "telegram vacancy")
    return _set_verdict(session, vacancy, is_matching, reason, score, model)


def mark_tg_sent(session, vacancy_id):
    return _set_sent(session, _require(session, TgVacancy, vacancy_id, "telegram vacancy"))


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------

def get_state(session, key):
    row = session.get(State, key)
    return row.value if row else None


def get_company_contacts(session, key):
    return session.get(CompanyContacts, key)


def known_ids(session):
    """Ids already in the database, to skip re-fetching their pages."""
    return set(session.scalars(select(Vacancy.id)))


def pending_match(session, limit=None):
    """Vacancies not yet checked against the CV, newest first."""
    stmt = (
        select(Vacancy)
        .where(Vacancy.is_matching.is_(None))
        .order_by(Vacancy.published_at.desc())
        .limit(limit)
    )
    return list(session.scalars(stmt))


def unsent_matches(session, limit=None):
    """Matching vacancies that have not been sent to Telegram yet, newest first."""
    stmt = (
        select(Vacancy)
        .where(Vacancy.is_matching.is_(True), Vacancy.sent_to_tg.is_(False))
        .order_by(Vacancy.published_at.desc())
        .limit(limit)
    )
    return list(session.scalars(stmt))


def tg_groups(session, enabled_only=False):
    stmt = select(TgGroup).order_by(TgGroup.added_at, TgGroup.chat_id)
    if enabled_only:
        stmt = stmt.where(TgGroup.enabled.is_(True))
    return list(session.scalars(stmt))


def tg_text_known(session, text_hash):
    """Has a message with this text (hash) been stored already, e.g. from another group?"""
    return session.scalar(select(TgVacancy.id).where(TgVacancy.text_hash == text_hash).limit(1)) is not None


def _newest_tg(session, limit, *conditions):
    stmt = (
        select(TgVacancy)
        .where(*conditions)
        .order_by(TgVacancy.posted_at.desc(), TgVacancy.id.desc())
        .limit(limit)
    )
    return list(session.scalars(stmt))


def pending_tg_vacancy_check(session, limit=None):
    """Telegram messages not yet checked for being a vacancy (step 1), newest first."""
    return _newest_tg(session, limit, TgVacancy.is_vacancy.is_(None))


def pending_tg_match(session, limit=None):
    """Telegram vacancies not yet checked against the CV (step 2), newest first."""
    return _newest_tg(session, limit, TgVacancy.is_vacancy.is_(True), TgVacancy.is_matching.is_(None))


def unsent_tg_matches(session, limit=None):
    """Matching Telegram vacancies the admin has not seen yet, newest first."""
    return _newest_tg(session, limit, TgVacancy.is_matching.is_(True), TgVacancy.sent_to_tg.is_(False))


def rejected_sort_key():
    """Sort key for browsing vacancies by date: publication time, else when we first saw it."""
    return func.coalesce(Vacancy.published_at, Vacancy.first_seen_at)


def rejected_page(session, after=None, limit=5):
    """Vacancies the LLM judged not matching the CV, newest first.

    `after` is the `(sort_key datetime, id)` of the last vacancy already shown (see `review_position`);
    only older ones are returned. Returns `(vacancies, remaining)`, where `remaining` is how many
    older ones are left after this page.
    """
    key = rejected_sort_key()
    base = select(Vacancy).where(Vacancy.is_matching.is_(False))
    if after is not None:
        after_key, after_id = after
        base = base.where(or_(key < after_key, and_(key == after_key, Vacancy.id < after_id)))
    page = list(session.scalars(base.order_by(key.desc(), Vacancy.id.desc()).limit(limit)))
    total = session.scalar(select(func.count()).select_from(base.subquery()))
    return page, total - len(page)


def review_position(vacancy):
    """The `after` cursor that continues right behind `vacancy` in `rejected_page`."""
    return vacancy.published_at or vacancy.first_seen_at, vacancy.id
