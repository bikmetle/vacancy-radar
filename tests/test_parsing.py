import json
from datetime import datetime, timedelta, timezone

import pytest

from hh import parse_applicable_vacancy_ids, parse_vacancy_page


def card(vacancy_id, link_text="Откликнуться", href=None, card_id=None, with_link=True):
    href = href if href is not None else f"/applicant/vacancy_response?vacancyId={vacancy_id}&employerId=9"
    link = (
        f'<a data-qa="vacancy-serp__vacancy_response" href="{href}">{link_text}</a>' if with_link else ""
    )
    return f'<div id="{card_id or vacancy_id}" class="vacancy-card--x">{link}</div>'


class TestApplicableIds:
    def test_returns_ids_with_apply_button(self):
        html = card(1) + card(2)
        assert parse_applicable_vacancy_ids(html) == ["1", "2"]

    def test_english_label(self):
        assert parse_applicable_vacancy_ids(card(1, link_text="Apply")) == ["1"]

    def test_skips_cards_without_apply_link_or_already_applied(self):
        html = card(1, with_link=False) + card(2, link_text="Вы откликнулись") + card(3)
        assert parse_applicable_vacancy_ids(html) == ["3"]

    def test_deduplicates_keeping_order(self):
        assert parse_applicable_vacancy_ids(card(5) + card(4) + card(5)) == ["5", "4"]

    def test_falls_back_to_card_id(self):
        html = card(0, href="/applicant/vacancy_response?employerId=9", card_id="777")
        assert parse_applicable_vacancy_ids(html) == ["777"]

    def test_no_id_anywhere_is_skipped(self):
        html = card(0, href="/applicant/vacancy_response?employerId=9", card_id="abc")
        assert parse_applicable_vacancy_ids(html) == []

    def test_empty_page(self):
        assert parse_applicable_vacancy_ids("<html></html>") == []


def vacancy_html(posting=None, extra=""):
    posting = posting if posting is not None else {
        "title": "Backend dev",
        "description": "<p>Write <b>Python</b></p><ul><li>APIs</li></ul>",
        "datePosted": "2026-12-17T07:47:21.3+03:00",
        "validThrough": "2027-01-16T07:47:21.3+03:00",
        "hiringOrganization": {"name": "Acme"},
        "employmentType": ["FULL_TIME"],
        "baseSalary": {
            "currency": "RUB",
            "value": {"minValue": 400000, "maxValue": 600000, "unitText": "MONTH"},
        },
        "jobLocation": {"address": {"addressLocality": "Новосибирск"}},
    }
    ld = f'<script type="application/ld+json">{json.dumps(posting, ensure_ascii=False)}</script>'
    body = """
      <a data-qa="vacancy-company-name" href="/employer/1085439?hhtmFrom=vacancy">Acme</a>
      <span data-qa="vacancy-experience">3–6&nbsp;лет</span>
      <span data-qa="vacancy-view-raw-address">Новосибирск , Ленина, 40</span>
      <span data-qa="vacancy-salary-compensation-type-net">на руки</span>
      <span data-qa="skills-element">Git</span>
      <span data-qa="skills-element">Английский&nbsp;— B1</span>
      <template>{&#34;workFormats&#34;:[{&#34;id&#34;:&#34;ON_SITE&#34;,&#34;text&#34;:&#34;x&#34;}],
        &#34;workFormats&#34;:[&#34;REMOTE&#34;,&#34;HYBRID&#34;]}</template>
    """
    return f"<html><head>{ld}</head><body>{body}{extra}</body></html>"


class TestVacancyPage:
    def test_full_page(self):
        v = parse_vacancy_page(vacancy_html(), 140591018)
        assert v["id"] == 140591018
        assert v["url"] == "https://hh.ru/vacancy/140591018"
        assert v["title"] == "Backend dev"
        assert v["employer_id"] == 1085439
        assert v["employer_name"] == "Acme"
        assert v["area"] == "Новосибирск"
        assert v["address"] == "Новосибирск , Ленина, 40"
        assert (v["salary_from"], v["salary_to"], v["salary_currency"], v["salary_period"]) == (
            400000, 600000, "RUB", "MONTH",
        )
        assert v["salary_gross"] is False  # "на руки" = net
        assert v["experience"] == "3–6 лет"
        assert v["employment_type"] == ["FULL_TIME"]
        assert v["key_skills"] == ["Git", "Английский — B1"]
        assert v["published_at"] == datetime(2026, 12, 17, 7, 47, 21, 300000, tzinfo=timezone(timedelta(hours=3)))
        assert v["expires_at"].year == 2027

    def test_description_is_plain_text(self):
        v = parse_vacancy_page(vacancy_html(), 1)
        assert "<" not in v["description"]
        assert "Python" in v["description"] and "APIs" in v["description"]

    def test_work_formats_picks_string_list_not_objects(self):
        assert parse_vacancy_page(vacancy_html(), 1)["work_formats"] == ["REMOTE", "HYBRID"]

    def test_gross_salary_flag(self):
        html = vacancy_html().replace("compensation-type-net", "compensation-type-gross")
        assert parse_vacancy_page(html, 1)["salary_gross"] is True

    def test_unknown_salary_type(self):
        html = vacancy_html().replace("compensation-type-net", "something-else")
        assert parse_vacancy_page(html, 1)["salary_gross"] is None

    def test_no_json_ld_returns_none(self):
        assert parse_vacancy_page("<html><body>captcha</body></html>", 1) is None

    def test_minimal_posting_has_none_not_errors(self):
        v = parse_vacancy_page(
            '<script type="application/ld+json">{"title": "T"}</script>', 5
        )
        assert v["title"] == "T"
        assert v["salary_from"] is None and v["employer_id"] is None
        assert v["work_formats"] is None and v["key_skills"] == []
        assert v["published_at"] is None and v["area"] is None

    def test_salary_as_plain_number_is_exact_amount(self):
        posting = {"title": "T", "baseSalary": {"currency": "USD", "value": 5000}}
        v = parse_vacancy_page(vacancy_html(posting), 1)
        assert (v["salary_from"], v["salary_to"], v["salary_currency"]) == (5000, 5000, "USD")

    def test_job_location_list_and_employment_type_string(self):
        posting = {
            "title": "T",
            "employmentType": "PART_TIME",
            "jobLocation": [{"address": {"addressLocality": "Казань"}}],
        }
        v = parse_vacancy_page(vacancy_html(posting), 1)
        assert v["area"] == "Казань"
        assert v["employment_type"] == ["PART_TIME"]

    @pytest.mark.parametrize("bad", ["not a date", "", None])
    def test_bad_dates_become_none(self, bad):
        v = parse_vacancy_page(vacancy_html({"title": "T", "datePosted": bad}), 1)
        assert v["published_at"] is None
