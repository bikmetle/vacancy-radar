# vacancy-radar

Scanner, run by cron on the owner's machine, that watches hh.ru, Habr Career, founditgulf.com and bayt.com for job vacancies,
scores them against the owner's CV with an LLM, and sends the matching ones to Telegram.

```
scan hh.ru + Habr Career + founditgulf + bayt  ->  store in SQLite  ->  LLM matches against CV.txt  ->  find company contacts  ->  send to Telegram
```

The same pipeline then runs over the *unread* messages of the owner's Telegram groups (the folder `TG_FOLDER`, read with
Telethon as the owner's own account), in two LLM steps: is the message a vacancy? -> does the vacancy fit the CV?

## Layout

- The scanner is the main process: `python -m hh scan` does one run and exits. There is no long-running bot, so
  Telegram is only where results go (and where the hh.ru login code is typed).
- `hh/__main__.py`: CLI: `scan`; `review [--reset]` (sends the next vacancies judged not matching); `groups`,
  `groups add [title part | id | @name | link]` (alone: lists the account's groups), `groups remove <id>`; `login`
  (hh.ru, code on the terminal, `--telegram` to type it in Telegram); `tg-setup` (guided Telegram setup: keys, login,
  group list) and `tg-login` (the login step alone, for Telethon, interactive, once).
- `hh/auth.py`: hh.ru login with an emailed one-time code; cookies/headers saved to `auth/`.
- `hh/client.py`: hh.ru HTTP client (search, vacancy fetch); logs in on its own when credentials are missing or expired.
- `hh/scan.py`: one scan: walk search result pages, store vacancies not seen before.
- `hh/habr.py`: one scan of career.habr.com (public search API + vacancy pages, no login). Rows go into the same
  `vacancies` table (Habr ids are >= 1e9, no clash with hh ids; `employer_id` stays empty), so matching, sending and
  `review` cover them. The search is `DEFAULT_SEARCH` there; `HABR_SCAN=0` turns it off.
- `hh/foundit.py`: founditgulf.com search, anonymous (no login): JSON search API, then the JobPosting of each new job
  page. Reuses the loop of `scan.scan()`; rows go into `vacancies` under the **negative** site job id, so matching,
  sending and `review` are shared with hh.ru. Runs after the hh.ru and Habr Career scans (also when those failed).
- `hh/bayt.py`: bayt.com search per country (HTML result pages, then the job panel JSON of each new job). Reuses the
  loop of `scan.scan()`; rows go into `vacancies` under 2e9 + job id. Cloudflare answers plain requests with a bot
  check (403), so it uses `curl_cffi` with a Firefox fingerprint, anonymously; off unless `BAYT_SCAN=1`. Checked live
  (2026-12-30) from the local machine: search pages and job panels load. Not checked live: page 2, the VPS. Parsing was
  built from the captures in `.local/bayt`.
- `hh/matcher.py`: LLM (OpenAI-compatible API) checks pending vacancies against `CV.txt`, and writes cover letters.
  `Source` selects what is judged: hh.ru vacancies (`HH_SOURCE`) or Telegram messages in two steps - `TG_CLASSIFY_SOURCE`
  (is it a vacancy? no CV in the prompt; also reads out title and company) then `TG_SOURCE` (does it fit the CV?, the same
  question as for hh.ru). `run_tg_job()` runs both.
- `hh/tg.py`: Telethon: adds the groups of the Telegram folder `TG_FOLDER` to `tg_groups`, reads their *unread* messages
  (each is taken once, older than `TG_MAX_AGE_DAYS` ignored), then marks the group read in Telegram once its messages are
  stored (groups / channels only, never private chats; `TG_MARK_READ=0` turns it off) into `tg_vacancies`, skips short /
  duplicate texts, takes @handles / emails / phones from the post, and opens teletype.in and telegra.ph description pages linked from
  a post (their text is stored in `linked_text` and shown to both LLM steps). Also finds groups for `groups add`, which accepts bot chats too (a vacancy bot's digests): read like a group, never marked read; chats with people are never touched.
  `TgSource` opens one connection per operation, one at a time. Session file: `auth/telegram.session`.
- `hh/contacts.py`: best-effort search for a company's public contacts (DuckDuckGo HTML + plain HTTP), cached in the DB.
  The owner's ISP answers DuckDuckGo's name with a wrong address, so `.env` sets `SEARCH_DOH_URL` (the search request
  then resolves over DNS-over-HTTPS, via `curl_cffi`). A search that does not answer is not cached.
- `hh/db.py`: SQLAlchemy models and helpers; SQLite `vacancies.db`. Tables: `vacancies` (all job sites), `company_contacts`,
  `tg_groups` (groups to search; `groups remove` only disables a row so the folder sync does not re-add it), `tg_vacancies`
  (one row per Telegram message: `is_vacancy` = step 1, `is_matching` = step 2, then the same sent fields as hh).
- `hh/scanner.py`: the run itself: hh.ru, Habr Career, founditgulf, bayt -> match -> send, then the Telegram groups
  the same way, then one report message. A failed step is reported and does not stop the others; `logs/scan.lock`
  keeps a second run from starting (and `groups add` from using the Telegram session meanwhile).
- `hh/commands.py`: what `review` and `groups` do.
- `hh/botapi.py`: Telegram Bot API over `requests`: sends messages, and waits (`getUpdates`) for the admin's reply
  with the hh.ru login code (`HH_CODE_TIMEOUT`, default 15 min).
- `hh/delivery.py`: sends matches and `review` pages. `hh/messages.py`: message texts.
  The `review` position is in the `state` table.
- `hh/config.py`: project paths, `.env` loading, `ConfigError`.
- `caddy/`: the global Caddy of the VPS (shared with other projects there): base `Caddyfile`, `sites/opencode-proxy.caddy`, `install.sh`.
- `auto-apply.py`, `test.py`: older standalone scripts, not part of the `hh` package.
- `tests/`: pytest (`requirements-dev.txt`).

## Configuration

Settings come from `.env` (template: `.env.sample`): `HH_EMAIL`, `AI_BASE_URL`, `OPENAI_KEY`,
`OPENAI_MODEL`, `TG_BOT_TOKEN`, `TG_ADMIN_ID`, `HH_CODE_TIMEOUT`,
`HH_SCAN_PAGES`, `HH_MATCH_LIMIT`, `HH_FIND_CONTACTS`, `HABR_SCAN`, `HABR_SCAN_PAGES`. Optional: `HH_DB_URL`, `CV_PATH`; for founditgulf
`FG_SCAN` (default 1), `FG_QUERY` (default `python`), `FG_LOCATIONS`, `FG_EXPERIENCE` (comma-separated, empty = any),
`FG_FRESHNESS_DAYS` (default 3), `FG_SCAN_PAGES` (default 10); for bayt.com
`BAYT_SCAN` (default 0), `BAYT_QUERY` (default `python`), `BAYT_LOCATIONS` (default `uae,saudi-arabia,qatar,oman,bahrain,kuwait`),
`BAYT_FRESHNESS_DAYS` (1, 7 or 30; default 7), `BAYT_SCAN_PAGES` (default 5); for Telegram groups
`TG_API_ID`, `TG_API_HASH` (from my.telegram.org/apps), `TG_FOLDER` (Telegram folder to read, e.g. `Job`), `TG_MAX_AGE_DAYS`
(ignore unread messages older than this, default 7), `TG_MARK_READ` (default 1), `TG_SESSION`.

Git-ignored, never commit: `.env`, `auth/` (holds the Telegram session, i.e. full access to the account), `CV.txt`, `vacancies.db`,
`logs/`, `hh-login/`, `.local/`.

## Run

It runs on the owner's machine (moved off the VPS on 2026-12-30), from `.venv`, started by the user's crontab:

```
0 */6 * * * cd /home/bikmetle/projects/vacancy-radar && .venv/bin/python -m hh scan >> logs/scan.log 2>&1
```

- By hand: `.venv/bin/python -m hh scan`. Output of cron runs: `logs/scan.log`.
- The crontab runs the working tree as it is, so an unfinished edit is what the next run executes.
- Cron does not make up for runs missed while the machine was off or asleep.
- The LLM (`AI_BASE_URL`, `127.0.0.1:8787`) is the local Caddy proxy, the user service `go-proxy.service`
  (`~/bin/Caddyfile`).
- The Telegram session in `auth/` must be used from one machine only: a second one gets it revoked.
- Telegram groups, first time: `python -m hh tg-setup` (saves `TG_API_ID` / `TG_API_HASH` to `.env`, logs in with
  phone, code and 2FA password, lists your groups), then `python -m hh groups add`.
- Tests: `pytest`.

## VPS

vacancy-radar no longer runs there. The VPS (`ssh hostkey`; sudo password: `SUDO_PASSWORD` in the local `.env`, never
write it into files, commits or logs) still runs the global Caddy from `caddy/`, shared with other projects, including
this repo's LLM proxy site on 8787. Apply changes to it with `sudo caddy/install.sh`; nginx owns ports 80/443 there.
