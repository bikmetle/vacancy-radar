"""Project paths and how settings are read from `.env` / the environment."""
import os
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ENV_PATH = PROJECT_ROOT / ".env"


class ConfigError(Exception):
    """A setting the program needs is missing or unusable."""


def load_env():
    """Put the settings from `.env` into the environment; variables already set win."""
    load_dotenv(ENV_PATH)


def env_flag(name):
    """An on/off setting that is on unless set to 0 / false / no / off."""
    return os.getenv(name, "1").strip().lower() not in ("0", "false", "no", "off")
