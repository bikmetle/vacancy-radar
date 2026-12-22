"""Check stored vacancies against the CV with an LLM.

    db.pending_match()  ->  ask the model: does this vacancy fit the CV?  ->  db.set_match()

Talks to any OpenAI-compatible endpoint: `OPENAI_KEY` + `AI_BASE_URL` (+ `OPENAI_MODEL`).
The CV (CV.txt in the project root) is sent with every request, as the first part of the
prompt. Requests run concurrently (`CONCURRENCY` at a time). A vacancy the model could not judge (network error, unparsable answer) stays
unevaluated (`is_matching IS NULL`) and is retried on the next run.
"""
import asyncio
import json
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import db
from .auth import PROJECT_ROOT

log = logging.getLogger(__name__)

DEFAULT_CV_PATH = PROJECT_ROOT / "CV.txt"
DEFAULT_MODEL = "gpt-5-mini"
DEFAULT_LIMIT = 100  # vacancies judged per run, so the first run over a big backlog stays bounded
MAX_CONSECUTIVE_FAILURES = 5  # a dead endpoint / bad key should not be tried for every vacancy
DESCRIPTION_LIMIT = 6000  # characters of the vacancy description sent to the model
REQUEST_TIMEOUT = 90  # seconds
CONCURRENCY = 10  # requests in flight at the same time

SYSTEM_PROMPT = """\
You screen job vacancies for one candidate. Decide whether the candidate should apply, \
judging only from the CV below and the vacancy you are given. Do not invent facts about \
either of them.

A vacancy MATCHES when the candidate meets its core requirements: the main language / \
stack, the seniority and years of experience (a modest gap is fine, a large one is not), \
and the location and work format the CV allows (check citizenship / work-authorisation and \
relocation requirements too). It does NOT match when the role is mainly in a different \
stack or field, needs core skills the CV lacks, is much more junior or senior, or cannot \
be done from where the candidate is or is willing to be.

Answer with one JSON object and nothing else:
{"is_matching": true or false, "score": integer 0-100 (how well it fits), \
"reason": "one to three short sentences naming the deciding factors"}

=== CV ===
"""

COVER_LETTER_PROMPT = """\
You write a short cover letter for the candidate below, for the vacancy you are given. \
Write in the first person, 3-5 sentences, friendly and professional: why the candidate fits \
this vacancy, naming the most relevant real experience and skills from the CV. Use only facts \
from the CV and the vacancy - never invent employers, numbers or skills. No placeholders, no \
subject line, no signature.

Answer with one JSON object and nothing else, the same letter in two languages:
{"ru": "the letter in Russian", "en": "the letter in English"}

=== CV ===
"""


TG_CLASSIFY_PROMPT = """\
You sort messages from Telegram job groups. Most of them are not vacancies: chatter, \
questions, the résumés of people looking for work, ads, news, courses. Decide whether the \
message is a VACANCY: an employer or recruiter offering a specific job. Judge only the message; \
do not decide whether anyone should apply.

Sometimes the message is only a short teaser and the description is on a page it links to; \
that page's text then follows the message, and the two together are the vacancy.

Answer with one JSON object and nothing else:
{"is_vacancy": true or false, "title": "the job title, short (empty if not a vacancy)", \
"company": "the hiring company's name, or an empty string if the text does not name one", \
"reason": "one short sentence"}
"""


class MatchConfigError(Exception):
    """Something needed for matching is missing (CV file, API key, ...)."""


@dataclass
class Verdict:
    is_matching: bool
    score: int | None
    reason: str


@dataclass
class Classification:
    """Step 1 for a Telegram message: is it a vacancy, and which one."""
    is_vacancy: bool
    title: str
    company: str
    reason: str


@dataclass
class MatchResult:
    evaluated: int = 0
    matched: int = 0
    failed: int = 0
    aborted: bool = False  # stopped early after MAX_CONSECUTIVE_FAILURES in a row
    remaining: int = 0  # still unevaluated (over the limit, failed, or not reached)
    last_error: str = ""  # the most recent failure, so a misconfiguration is visible in Telegram

    @property
    def rejected(self):
        return self.evaluated - self.matched

    def summary(self):
        text = (
            f"checked {self.evaluated} vacancies against the CV: "
            f"{self.matched} match, {self.rejected} do not"
        )
        if self.failed:
            text += f", {self.failed} could not be checked (will retry next time)"
        if self.aborted:
            text += f". Stopped early after {MAX_CONSECUTIVE_FAILURES} failures in a row - check OPENAI_KEY, AI_BASE_URL, OPENAI_MODEL"
        elif self.remaining:
            text += f". {self.remaining} still waiting"
        text += "."
        if self.last_error:
            text += f"\nLast error: {self.last_error}"
        return text


def load_cv(path=None):
    path = Path(path or os.getenv("CV_PATH") or DEFAULT_CV_PATH)
    try:
        text = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        raise MatchConfigError(
            f"CV file not found: {path}. Create CV.txt in the project root with your CV as plain "
            "text - vacancies are matched against it (or set CV_PATH in .env to another file)."
        ) from None
    if not text:
        raise MatchConfigError(f"CV file is empty: {path}. Put your CV in it as plain text.")
    return text


def make_client():
    """Async OpenAI client for `OPENAI_KEY` / `AI_BASE_URL` (the base URL is optional)."""
    from openai import AsyncOpenAI

    api_key = os.getenv("OPENAI_KEY") or os.getenv("OPENAI_API_KEY")
    if not api_key:
        raise MatchConfigError("OPENAI_KEY is not set in .env")
    return AsyncOpenAI(
        api_key=api_key,
        base_url=os.getenv("AI_BASE_URL") or None,
        timeout=REQUEST_TIMEOUT,
        max_retries=1,
    )


def _salary(v):
    if v.salary_from is None and v.salary_to is None:
        return "not specified"
    parts = f"{v.salary_from or '?'} - {v.salary_to or '?'} {v.salary_currency or ''}".strip()
    extras = [x for x in (v.salary_period, {True: "gross", False: "net"}.get(v.salary_gross)) if x]
    return f"{parts} ({', '.join(extras)})" if extras else parts


def describe_vacancy(v):
    """The vacancy as plain text for the model."""
    description = (v.description or "").strip()
    if len(description) > DESCRIPTION_LIMIT:
        description = description[:DESCRIPTION_LIMIT] + " [...]"
    lines = [
        f"Title: {v.title or '-'}",
        f"Company: {v.employer_name or '-'}",
        f"Location: {', '.join(x for x in (v.area, v.address) if x) or '-'}",
        f"Work format: {', '.join(v.work_formats or []) or '-'}",
        f"Employment: {', '.join(v.employment_type or []) or '-'}",
        f"Experience: {v.experience or '-'}",
        f"Salary: {_salary(v)}",
        f"Key skills: {', '.join(v.key_skills or []) or '-'}",
        "",
        "Description:",
        description or "-",
    ]
    return "\n".join(lines)


_TRUE, _FALSE = {"true", "yes"}, {"false", "no"}


def parse_verdict(text):
    """Verdict from the model's answer; ValueError if it is not what the prompt asked for."""
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        raise ValueError(f"no JSON object in the answer: {text[:200]!r}")
    try:
        data = json.loads(text[start:end + 1])
    except ValueError as e:
        raise ValueError(f"answer is not valid JSON: {text[:200]!r}") from e

    flag = data.get("is_matching")
    if isinstance(flag, str) and flag.strip().lower() in _TRUE | _FALSE:
        flag = flag.strip().lower() in _TRUE
    if not isinstance(flag, bool):
        raise ValueError(f"'is_matching' is missing or not a boolean: {text[:200]!r}")

    score = data.get("score")
    if isinstance(score, str) and re.fullmatch(r"\d+(\.\d+)?", score.strip()):
        score = float(score)
    score = max(0, min(100, round(score))) if isinstance(score, (int, float)) and not isinstance(score, bool) else None

    reason = str(data.get("reason") or "").strip()
    return Verdict(flag, score, reason)


POST_TEXT_LIMIT = 3000  # characters of the message itself sent to the model


def describe_post(v):
    """A Telegram message (and the page it links to, if one was read) as plain text for the model."""
    text = (v.text or "").strip()
    if len(text) > POST_TEXT_LIMIT:
        text = text[:POST_TEXT_LIMIT] + " [...]"
    lines = [f"Group: {v.chat_title or '-'}", f"Posted by: {v.sender or '-'}", "", "Message:", text]
    linked = (getattr(v, "linked_text", None) or "").strip()
    if linked:
        if len(linked) > DESCRIPTION_LIMIT:
            linked = linked[:DESCRIPTION_LIMIT] + " [...]"
        lines += ["", "Page linked from the message:", linked]
    return "\n".join(lines)


def _json_object(text):
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        raise ValueError(f"no JSON object in the answer: {text[:200]!r}")
    try:
        return json.loads(text[start:end + 1])
    except ValueError as e:
        raise ValueError(f"answer is not valid JSON: {text[:200]!r}") from e


def parse_classification(text):
    """Classification from the model's answer; ValueError if it is not what the prompt asked for."""
    data = _json_object(text)
    flag = data.get("is_vacancy")
    if isinstance(flag, str) and flag.strip().lower() in _TRUE | _FALSE:
        flag = flag.strip().lower() in _TRUE
    if not isinstance(flag, bool):
        raise ValueError(f"'is_vacancy' is missing or not a boolean: {text[:200]!r}")
    field = lambda key: str(data.get(key) or "").strip()  # noqa: E731
    return Classification(flag, field("title")[:200], field("company")[:200], field("reason"))


async def classify_post(client, model, cv, post):
    """Step 1: ask the model whether a Telegram message is a vacancy. (`cv` is not needed, nor sent.)"""
    response = await client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": TG_CLASSIFY_PROMPT},
            {"role": "user", "content": describe_post(post)},
        ],
    )
    return parse_classification(response.choices[0].message.content or "")


async def evaluate_post(client, model, cv, post):
    """Step 2: does the Telegram vacancy fit the CV? Same question and answer as for hh.ru."""
    return await evaluate(client, model, cv, post, describe_post)


async def evaluate(client, model, cv, vacancy, describe=describe_vacancy):
    """Ask the model about one vacancy. Raises on API errors or an unusable answer."""
    response = await client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT + cv},
            {"role": "user", "content": describe(vacancy)},
        ],
    )
    return parse_verdict(response.choices[0].message.content or "")


def parse_cover_letter(text):
    """(russian, english) from the model's answer; ValueError if either part is missing."""
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        raise ValueError(f"no JSON object in the answer: {text[:200]!r}")
    try:
        data = json.loads(text[start:end + 1])
    except ValueError as e:
        raise ValueError(f"answer is not valid JSON: {text[:200]!r}") from e
    ru, en = (str(data.get(k) or "").strip() for k in ("ru", "en"))
    if not ru or not en:
        raise ValueError(f"'ru' or 'en' is missing in the answer: {text[:200]!r}")
    return ru, en


async def write_cover_letter(client, model, cv, vacancy, describe=describe_vacancy):
    """Short cover letter for one vacancy, as (russian, english). Raises on API errors.

    `describe` turns the vacancy into text for the model (`describe_post` for Telegram messages).
    """
    response = await client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": COVER_LETTER_PROMPT + cv},
            {"role": "user", "content": describe(vacancy)},
        ],
    )
    return parse_cover_letter(response.choices[0].message.content or "")


def cover_letter_for(vacancy, describe=describe_vacancy):
    """Blocking: the cover letter for `vacancy`, configured from .env like run_job()."""
    cv = load_cv()
    model = os.getenv("OPENAI_MODEL") or DEFAULT_MODEL

    async def go():
        return await write_cover_letter(make_client(), model, cv, vacancy, describe)

    return asyncio.run(go())


def cover_letter_for_post(post):
    """Blocking: the cover letter for a Telegram message."""
    return cover_letter_for(post, describe_post)


@dataclass(frozen=True)
class Source:
    """Where vacancies to judge come from and where verdicts go: hh.ru rows or Telegram messages."""
    pending: Callable      # (session, limit) -> items without a verdict, newest first
    evaluate: Callable     # async (client, model, cv, item) -> Verdict (or Classification)
    store: Callable        # (session, item, verdict, model) -> None
    positive: Callable = lambda verdict: verdict.is_matching  # what counts as a hit in MatchResult.matched


def _store_hh(session, vacancy, verdict, model):
    db.set_match(session, vacancy.id, verdict.is_matching,
                 reason=verdict.reason, score=verdict.score, model=model)


def _store_tg_check(session, post, found, model):
    db.set_tg_vacancy_check(session, post.id, found.is_vacancy, title=found.title,
                            employer_name=found.company, reason=found.reason, model=model)


def _store_tg(session, post, verdict, model):
    db.set_tg_match(session, post.id, verdict.is_matching, reason=verdict.reason, score=verdict.score, model=model)


HH_SOURCE = Source(db.pending_match, evaluate, _store_hh)
# Telegram messages, in two steps: is it a vacancy (no CV involved) -> does a vacancy fit the CV.
TG_CLASSIFY_SOURCE = Source(db.pending_tg_vacancy_check, classify_post, _store_tg_check,
                            positive=lambda found: found.is_vacancy)
TG_SOURCE = Source(db.pending_tg_match, evaluate_post, _store_tg)


async def _match_pending(client, model, cv, session_factory, limit, max_failures, concurrency, source):
    result = MatchResult()

    with session_factory() as session:
        pending = source.pending(session, limit)
        gate = asyncio.Semaphore(max(1, concurrency))
        in_a_row = 0

        async def judge(vacancy):
            nonlocal in_a_row
            async with gate:
                if result.aborted:  # the endpoint is dead: do not start new requests
                    return
                try:
                    verdict = await source.evaluate(client, model, cv, vacancy)
                except Exception as e:
                    result.failed += 1
                    in_a_row += 1
                    result.last_error = f"{type(e).__name__}: {e}"[:300]
                    log.error("could not check vacancy %s", vacancy.id, exc_info=True)
                    if in_a_row >= max_failures:
                        result.aborted = True
                    return
            # Back on the event loop thread with no await below, so the shared session is
            # never used by two vacancies at once.
            try:
                source.store(session, vacancy, verdict, model)
                session.commit()
            except Exception as e:
                session.rollback()
                result.failed += 1
                in_a_row += 1
                result.last_error = f"{type(e).__name__}: {e}"[:300]
                log.exception("could not store the verdict for vacancy %s", vacancy.id)
                return
            in_a_row = 0
            result.evaluated += 1
            result.matched += bool(source.positive(verdict))

        await asyncio.gather(*(judge(v) for v in pending))
        result.remaining = len(source.pending(session))

    log.info(result.summary())
    return result


def match_pending(client, model, cv, session_factory=None, limit=DEFAULT_LIMIT,
                  max_failures=MAX_CONSECUTIVE_FAILURES, concurrency=CONCURRENCY, source=None):
    """Judge vacancies that have no verdict yet and store the verdicts. Returns a MatchResult.

    `source` picks what is judged: hh.ru vacancies (default), or for Telegram messages
    `TG_CLASSIFY_SOURCE` (step 1: is it a vacancy) / `TG_SOURCE` (step 2: does it fit the CV).

    Blocking (runs its own event loop; the bot calls it from a worker thread). Up to
    `concurrency` requests are in flight at once.
    """
    return asyncio.run(_match_pending(client, model, cv, session_factory or db.Session,
                                      limit, max_failures, concurrency, source or HH_SOURCE))


def run_job(limit=None, source=None):
    """The job used by the bot (`source=TG_SOURCE` for Telegram messages).

    The CV is loaded first, so a missing CV.txt is reported on the very first run instead of
    only once there are vacancies to check. The API key is needed only when there is work.
    """
    source = source or HH_SOURCE
    cv = load_cv()
    db.init_db()
    with db.Session() as session:
        if not source.pending(session, 1):
            return MatchResult()
    limit = limit or int(os.getenv("HH_MATCH_LIMIT") or DEFAULT_LIMIT)
    return match_pending(make_client(), os.getenv("OPENAI_MODEL") or DEFAULT_MODEL, cv, limit=limit,
                         source=source)


DEFAULT_CLASSIFY_LIMIT = 500  # messages sorted per run; step 1 is cheap (no CV in the prompt)


@dataclass
class TgJobResult:
    """Outcome of both steps over Telegram messages."""
    classified: MatchResult  # `matched` = messages that are vacancies
    matched: MatchResult     # `matched` = vacancies that fit the CV

    def summary(self):
        """Text for the admin; '' when there was nothing to do."""
        c, m = self.classified, self.matched
        parts = []
        if c.evaluated or c.failed:
            text = f"sorted {c.evaluated} new messages: {c.matched} are vacancies"
            if c.failed:
                text += f", {c.failed} could not be checked (will retry next time)"
            if c.aborted:
                text += f". Stopped early after {MAX_CONSECUTIVE_FAILURES} failures in a row"
            if c.last_error:
                text += f"\nLast error: {c.last_error}"
            parts.append(text + ".")
        if m.evaluated or m.failed:
            parts.append(m.summary())
        return "\n".join(parts)


def run_tg_job(limit=None):
    """The job used by the bot for Telegram messages: step 1 (is it a vacancy), then step 2 (does it fit the CV).

    Like `run_job`, the CV is loaded first and the API key is needed only when there is work.
    """
    cv = load_cv()
    db.init_db()
    with db.Session() as session:
        if not db.pending_tg_vacancy_check(session, 1) and not db.pending_tg_match(session, 1):
            return TgJobResult(MatchResult(), MatchResult())
    model = os.getenv("OPENAI_MODEL") or DEFAULT_MODEL
    limit = limit or int(os.getenv("HH_MATCH_LIMIT") or DEFAULT_LIMIT)
    classified = match_pending(make_client(), model, cv, limit=DEFAULT_CLASSIFY_LIMIT, source=TG_CLASSIFY_SOURCE)
    if classified.aborted:  # the endpoint is down: do not try the second step against it
        return TgJobResult(classified, MatchResult())
    return TgJobResult(classified, match_pending(make_client(), model, cv, limit=limit, source=TG_SOURCE))
