"""SQLite storage (SQLAlchemy) for tracking vacancies through the pipeline:

    scraped  ->  matched against the CV  ->  sent to Telegram  ->  applied

One row per hh.ru vacancy. Re-scraping a vacancy refreshes the scraped fields only; the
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

All datetimes are stored as naive UTC (SQLite has no time zones).
"""
import os
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Index,
    Integer,
    String,
    Text,
    and_,
    create_engine,
    func,
    or_,
    select,
    update,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

PROJECT_ROOT = Path(__file__).resolve().parent.parent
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
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)  # hh.ru vacancy id
    url: Mapped[str] = mapped_column(String)

    # --- scraped from hh.ru ----------------------------------------------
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
    contacts: Mapped[dict | None] = mapped_column(JSON)  # recruiter name / email / phones, if known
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


def set_match(session, vacancy_id, is_matching, reason=None, score=None, model=None):
    """Record the CV-match verdict for a vacancy."""
    vacancy = session.get(Vacancy, int(vacancy_id))
    if vacancy is None:
        raise KeyError(f"vacancy {vacancy_id} is not in the database")
    vacancy.is_matching = bool(is_matching)
    vacancy.match_reason = reason
    vacancy.match_score = score
    vacancy.matched_by = model
    vacancy.matched_at = utcnow()
    session.flush()
    return vacancy


def save_company_contacts(session, key, name, data):
    """Remember what the contact search found (`data` None = nothing) and when."""
    row = session.get(CompanyContacts, key)
    if row is None:
        row = CompanyContacts(key=key)
        session.add(row)
    row.name, row.data, row.searched_at = name, data, utcnow()
    session.flush()
    return row


def mark_sent(session, vacancy_id):
    """Mark a vacancy as sent to Telegram (i.e. seen)."""
    vacancy = session.get(Vacancy, int(vacancy_id))
    if vacancy is None:
        raise KeyError(f"vacancy {vacancy_id} is not in the database")
    vacancy.sent_to_tg = True
    vacancy.sent_to_tg_at = utcnow()
    session.flush()
    return vacancy


def mark_applied(session, vacancy_id, cover_letter=None):
    vacancy = session.get(Vacancy, int(vacancy_id))
    if vacancy is None:
        raise KeyError(f"vacancy {vacancy_id} is not in the database")
    vacancy.applied = True
    vacancy.applied_at = utcnow()
    vacancy.cover_letter = cover_letter
    session.flush()
    return vacancy


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------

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
