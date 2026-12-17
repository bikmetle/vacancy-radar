"""Tools for working with hh.ru."""
from .auth import LoginError, load_auth, login, save_auth
from .client import HH, VacancyIdsNotFoundError, parse_applicable_vacancy_ids

__all__ = [
    "HH",
    "LoginError",
    "VacancyIdsNotFoundError",
    "load_auth",
    "login",
    "parse_applicable_vacancy_ids",
    "save_auth",
]
