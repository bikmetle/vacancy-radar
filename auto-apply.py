import logging
import os
from pathlib import Path
import requests
from dotenv import load_dotenv
from openai import OpenAI
from hh import HH, VacancyIdsNotFoundError

logging.basicConfig(level=logging.INFO, format="%(message)s")

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))

hh = HH.from_auth_dir()
headers_dict = hh.headers
cookies_dict = hh.cookies
RESUME_HASH = os.getenv("HH_RESUME_HASH", "64931b3aff0e1f688b0039ed1f4d3754636371")

vacancy_ids = []

def read_cv():
    cv_path = BASE_DIR / "cv-ru.txt"
    return cv_path.read_text(encoding="utf-8")


def make_cover_letter(cv_text, vacancy_description):
    response = client.responses.create(
        model=os.getenv("OPENAI_MODEL", "gpt-5-mini"),
        instructions=(
            "You write short, human-sounding Russian cover letters for hh.ru job applications. "
            "Write like a real applicant: warm, specific, and not too polished or template-like. "
            "Use only facts from the CV and connect them naturally to the vacancy requirements. "
            "Do not invent experience, companies, education, salary, or availability. "
            "Avoid generic phrases, buzzwords, exaggerated enthusiasm, and long formal openings. "
            "Keep it professional, friendly, and under 160 words."
        ),
        input=f"""
CV:
{cv_text}

Vacancy description:
{vacancy_description}

Write a personalized cover letter in Russian. Mention the strongest matching skills.
""".strip(),
    )
    return response.output_text.strip()


def make_apply_headers(vacancy_id):
    xsrf_token = cookies_dict.get("_xsrf", "")
    return {
        "Accept": "application/json",
        "User-Agent": headers_dict.get("User-Agent", ""),
        "X-hhtmSource": "vacancy",
        "X-hhtmFrom": "vacancy_search_list",
        "X-Requested-With": "XMLHttpRequest",
        "X-Xsrftoken": xsrf_token,
        "X-GIB-GSSCgib-w-hh": cookies_dict.get("gsscgib-w-hh", ""),
        "X-GIB-FGSSCgib-w-hh": cookies_dict.get("fgsscgib-w-hh", ""),
        "Origin": "https://hh.ru",
        "Referer": (
            f"https://hh.ru/vacancy/{vacancy_id}"
            "?query=python+developer&hhtmFrom=vacancy_search_list"
        ),
    }


def apply_to_vacancy(session, vacancy_id, cover_letter):
    url = "https://hh.ru/applicant/vacancy_response/popup"
    xsrf_token = cookies_dict.get("_xsrf", "")
    fields = {
        "_xsrf": xsrf_token,
        "vacancy_id": str(vacancy_id),
        "resume_hash": RESUME_HASH,
        "ignore_postponed": "true",
        "incomplete": "false",
        "mark_applicant_visible_in_vacancy_country": "false",
        "country_ids": "[]",
        "letter": cover_letter,
        "lux": "true",
        "withoutTest": "no",
        "hhtmFromLabel": "",
        "hhtmSourceLabel": "",
    }
    files = {name: (None, value) for name, value in fields.items()}

    response = session.post(
        url,
        files=files,
        headers=make_apply_headers(vacancy_id),
        cookies=cookies_dict,
        timeout=30,
    )

    if response.status_code != 200:
        print(f"Apply failed for vacancy {vacancy_id}: {response.status_code}")
        print(response.text[:100])
        return False

    print(f"Applied to vacancy {vacancy_id}")
    return True


for i in range(10):
    try:
        vacancy_ids.extend(hh.get_vacancy_ids(i))
    except VacancyIdsNotFoundError:
        break

cv_text = read_cv()

# Separate session: the apply POST is an XHR and must not carry the
# navigation headers hh.session sends by default.
apply_session = requests.Session()
for vid in vacancy_ids:
    vacancy_description = hh.get_vacancy_description(vid)

    cover_letter = make_cover_letter(cv_text, vacancy_description)
    print(f"\nCover letter for vacancy https://hh.ru/vacancy/{vid}:\n{cover_letter}\n")

    apply_to_vacancy(apply_session, vid, cover_letter)
