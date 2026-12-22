# vacancy-radar

Telegram-controlled pipeline that watches hh.ru for job vacancies, scores them against the
owner's CV with an LLM, and sends the matching ones to Telegram.

```
scan hh.ru  ->  store in SQLite  ->  LLM matches against CV.txt  ->  find company contacts  ->  send to Telegram
```

## Layout

- `hh/__main__.py`: CLI: `python -m hh login` (log in to hh.ru) and `python -m hh bot` (run the Telegram bot).
- `hh/auth.py`: hh.ru login with an emailed one-time code; cookies/headers saved to `auth/`.
- `hh/client.py`: hh.ru HTTP client (search, vacancy fetch); logs in on its own when credentials are missing or expired.
- `hh/scan.py`: one scan: walk search result pages, store vacancies not seen before.
- `hh/matcher.py`: LLM (OpenAI-compatible API) checks pending vacancies against `CV.txt`.
- `hh/contacts.py`: best-effort search for a company's public contacts (DuckDuckGo HTML + plain HTTP), cached in the DB.
- `hh/db.py`: SQLAlchemy models and helpers; SQLite `vacancies.db`.
- `hh/bot.py`: aiogram Telegram bot; admin remote control, scheduled scans every `HH_SCAN_INTERVAL_HOURS`, `/check` starts one, `/review` pages through vacancies judged not matching (newest first; `/review reset` restarts).
- `hh/bridge.py`: Redis bridge so the login code (emailed by hh.ru) can be sent to the blocked login process through the Telegram bot.
- `auto-apply.py`, `test.py`: older standalone scripts, not part of the `hh` package.
- `tests/`: pytest (`requirements-dev.txt`, uses fakeredis).

## Configuration

Settings come from `.env` (template: `.env.sample`): `HH_EMAIL`, `AI_BASE_URL`, `OPENAI_KEY`,
`OPENAI_MODEL`, `TG_BOT_TOKEN`, `TG_ADMIN_ID`, `REDIS_URL`, `HH_SCAN_INTERVAL_HOURS`,
`HH_SCAN_PAGES`, `HH_MATCH_LIMIT`, `HH_FIND_CONTACTS`. Optional: `HH_DB_URL`, `CV_PATH`.

Git-ignored, never commit: `.env`, `auth/`, `CV.txt`, `vacancies.db`, `hh-login/`.

## Run

- Local: `python -m hh bot` (needs Redis at `REDIS_URL`).
- Docker: `docker compose up -d --build` (set `APP_UID=$(id -u)` in `.env` if your host uid is not 1000). Compose runs the bot plus Redis, mounts `./auth` and `./CV.txt`,
  keeps the DB in the `data` volume, and overrides `REDIS_URL` / `HH_DB_URL`.
  The LLM goes through a `caddy` service (`caddy/Caddyfile`, same rewriting proxy as the one on the dev machine, to
  opencode.ai); compose sets `AI_BASE_URL=http://caddy:8787/v1` for the bot, so `.env` keeps the local `127.0.0.1:8787` value.
- Tests: `pytest`.

## Deployment (VPS)

- Connect with `ssh hostkey`.
- If sudo is needed, the password is `SUDO_PASSWORD` in the local `.env`. Read it from there; never
  write it into files, commits, or logs.
- Deployed at `~/vacancy-radar` on the VPS (git clone of `dev`, over https). `.env`, `auth/` and `CV.txt` are
  copied there by hand (scp), with `SUDO_PASSWORD` stripped from the VPS `.env`. VPS host uid is 1003, so the
  VPS `.env` sets `APP_UID=1003`. Update with `git pull && docker compose up -d --build`.
