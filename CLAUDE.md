# vacancy-radar

Telegram-controlled pipeline that watches hh.ru, Habr Career and founditgulf.com for job vacancies, scores them
against the owner's CV with an LLM, and sends the matching ones to Telegram.

```
scan hh.ru + Habr Career + founditgulf  ->  store in SQLite  ->  LLM matches against CV.txt  ->  find company contacts  ->  send to Telegram
```

The same pipeline then runs over the *unread* messages of the owner's Telegram groups (the folder `TG_FOLDER`, read with
Telethon as the owner's own account), in two LLM steps: is the message a vacancy? -> does the vacancy fit the CV?

## Layout

- `hh/__main__.py`: CLI: `python -m hh login` (log in to hh.ru), `python -m hh tg-setup` (guided Telegram setup: keys, login, group list) and `tg-login` (the login step alone, for
  Telethon, interactive, once) and `python -m hh bot` (run the Telegram bot).
- `hh/auth.py`: hh.ru login with an emailed one-time code; cookies/headers saved to `auth/`.
- `hh/client.py`: hh.ru HTTP client (search, vacancy fetch); logs in on its own when credentials are missing or expired.
- `hh/scan.py`: one scan: walk search result pages, store vacancies not seen before.
- `hh/habr.py`: one scan of career.habr.com (public search API + vacancy pages, no login). Rows go into the same
  `vacancies` table (Habr ids are >= 1e9, no clash with hh ids; `employer_id` stays empty), so matching, sending and
  `/review` cover them. The search is `DEFAULT_SEARCH` there; `HABR_SCAN=0` turns it off.
- `hh/foundit.py`: founditgulf.com search, anonymous (no login): JSON search API, then the JobPosting of each new job
  page. Reuses the loop of `scan.scan()`; rows go into `vacancies` under the **negative** site job id, so matching,
  sending and `/review` are shared with hh.ru. Runs after the hh.ru and Habr Career scans (also when those failed).
- `hh/bayt.py`: bayt.com search per country (HTML result pages, then the job panel JSON of each new job). Reuses the
  loop of `scan.scan()`; rows go into `vacancies` under 2e9 + job id. Cloudflare answers plain requests with a bot
  check (403), so it uses `curl_cffi` with a Firefox fingerprint, anonymously; off unless `BAYT_SCAN=1`. Checked live
  (2026-12-30): a search page loads with that fingerprint. Not checked live: job panels, page 2, the VPS. Parsing was
  built from the captures in `.local/bayt`.
- `hh/matcher.py`: LLM (OpenAI-compatible API) checks pending vacancies against `CV.txt`, and writes cover letters.
  `Source` selects what is judged: hh.ru vacancies (`HH_SOURCE`) or Telegram messages in two steps - `TG_CLASSIFY_SOURCE`
  (is it a vacancy? no CV in the prompt; also reads out title and company) then `TG_SOURCE` (does it fit the CV?, the same
  question as for hh.ru). `run_tg_job()` runs both.
- `hh/tg.py`: Telethon: adds the groups of the Telegram folder `TG_FOLDER` to `tg_groups`, reads their *unread* messages
  (each is taken once, older than `TG_MAX_AGE_DAYS` ignored), then marks the group read in Telegram once its messages are
  stored (groups / channels only, never private chats; `TG_MARK_READ=0` turns it off) into `tg_vacancies`, skips short /
  duplicate texts, takes @handles / emails / phones from the post, and opens teletype.in and telegra.ph description pages linked from
  a post (their text is stored in `linked_text` and shown to both LLM steps). Also finds groups for `/addgroup`, which accepts bot chats too (a vacancy bot's digests): read like a group, never marked read; chats with people are never touched.
  `TgSource` opens one connection per operation, one at a time. Session file: `auth/telegram.session`.
- `hh/contacts.py`: best-effort search for a company's public contacts (DuckDuckGo HTML + plain HTTP), cached in the DB.
- `hh/db.py`: SQLAlchemy models and helpers; SQLite `vacancies.db`. Tables: `vacancies` (hh.ru, Habr Career, founditgulf), `company_contacts`,
  `tg_groups` (groups to search; `/delgroup` only disables a row so the folder sync does not re-add it), `tg_vacancies`
  (one row per Telegram message: `is_vacancy` = step 1, `is_matching` = step 2, then the same sent fields as hh).
- `hh/bot.py`: aiogram Telegram bot: admin commands, outbox relay, startup wiring. Scheduled scans (`hh/scanner.py`) run daily at `HH_SCAN_TIMES` (UTC, default 06:00 and 10:00), `/check` starts one, `/review` pages through vacancies judged not matching (newest first; `/review reset` restarts).
  Every scan reads hh.ru, then Habr Career (`Scanner.habr_scan_fn`), then matches and sends both.
  After that part of every scan (`/check` or scheduled) the Telegram groups are scanned, matched and sent the same
  way (`Scanner.tg_*_fn`, hh/scanner.py). `/groups`, `/addgroup [title part | id | @name | link]` (alone: lists the account's groups),
  `/delgroup <id>` (disables) manage `tg_groups`. Telegram is optional: without `TG_API_ID` / `TG_API_HASH` the bot only does hh.ru.
- `hh/scanner.py`: the daily schedule and the steps of one run (scan -> match -> send).
- `hh/delivery.py`: sends matches and `/review` pages. `hh/messages.py`: message texts.
- `hh/config.py`: project paths, `.env` loading, `ConfigError`.
- `caddy/`: the server's global Caddy: base `Caddyfile`, `sites/opencode-proxy.caddy`, `install.sh`.
- `hh/bridge.py`: Redis bridge so the login code (emailed by hh.ru) can be sent to the blocked login process through the Telegram bot.
- `auto-apply.py`, `test.py`: older standalone scripts, not part of the `hh` package.
- `tests/`: pytest (`requirements-dev.txt`, uses fakeredis).

## Configuration

Settings come from `.env` (template: `.env.sample`): `HH_EMAIL`, `AI_BASE_URL`, `OPENAI_KEY`,
`OPENAI_MODEL`, `TG_BOT_TOKEN`, `TG_ADMIN_ID`, `REDIS_URL`, `HH_SCAN_TIMES`,
`HH_SCAN_PAGES`, `HH_MATCH_LIMIT`, `HH_FIND_CONTACTS`, `HABR_SCAN`, `HABR_SCAN_PAGES`. Optional: `HH_DB_URL`, `CV_PATH`; for founditgulf
`FG_SCAN` (default 1), `FG_QUERY` (default `python`), `FG_LOCATIONS`, `FG_EXPERIENCE` (comma-separated, empty = any),
`FG_FRESHNESS_DAYS` (default 3), `FG_SCAN_PAGES` (default 10); for bayt.com
`BAYT_SCAN` (default 0), `BAYT_QUERY` (default `python`), `BAYT_LOCATIONS` (default `uae,saudi-arabia,qatar,oman`),
`BAYT_FRESHNESS_DAYS` (1, 7 or 30; default 7), `BAYT_SCAN_PAGES` (default 5); for Telegram groups
`TG_API_ID`, `TG_API_HASH` (from my.telegram.org/apps), `TG_FOLDER` (Telegram folder to read, e.g. `Job`), `TG_MAX_AGE_DAYS`
(ignore unread messages older than this, default 7), `TG_MARK_READ` (default 1), `TG_SESSION`.

Git-ignored, never commit: `.env`, `auth/` (holds the Telegram session, i.e. full access to the account), `CV.txt`, `vacancies.db`, `hh-login/`.

## Run

- Local: `python -m hh bot` (needs Redis at `REDIS_URL`).
- Docker: `docker compose up -d --build` (set `APP_UID=$(id -u)` in `.env` if your host uid is not 1000). Compose runs the bot plus Redis, mounts `./auth` and `./CV.txt`,
  keeps the DB in the `data` volume, and overrides `REDIS_URL` / `HH_DB_URL`.
  The LLM goes through the host's global Caddy (not a compose service): compose sets
  `AI_BASE_URL=${DOCKER_AI_BASE_URL:-http://host.docker.internal:8787/v1}`, so `.env` keeps the local `127.0.0.1:8787` value.
- Telegram groups, first time: `python -m hh tg-setup` (Docker: `docker compose run --rm bot python -m hh tg-setup`;
  saves `TG_API_ID` / `TG_API_HASH` to `.env`, logs in with phone, code and 2FA password, lists your groups), then `/addgroup`
  in the bot. `tg-login` is the login step alone.
- Tests: `pytest`.

## Deployment (VPS)

- Connect with `ssh hostkey`.
- If sudo is needed, the password is `SUDO_PASSWORD` in the local `.env`. Read it from there; never
  write it into files, commits, or logs.
- Deployed at `~/vacancy-radar` on the VPS (git clone of `main`, over https). `.env`, `auth/` and `CV.txt` are
  copied there by hand (scp), with `SUDO_PASSWORD` stripped from the VPS `.env`. VPS host uid is 1003, so the
  VPS `.env` sets `APP_UID=1003`. Update with `git pull && docker compose up -d --build --remove-orphans`.
- Global Caddy: systemd service shared by all projects on the VPS; `/etc/caddy/sites/*.caddy`, this project's proxy
  on 8787 (localhost and docker0 only, ufw rule for containers). Apply changes with `sudo caddy/install.sh`.
  nginx owns ports 80/443 there, so Caddy must not take them.
