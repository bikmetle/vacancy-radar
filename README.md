# vacancy-radar

A scanner that watches [hh.ru](https://hh.ru), [Habr Career](https://career.habr.com), [founditgulf.com](https://www.founditgulf.com), [bayt.com](https://www.bayt.com)
and your Telegram job groups, asks an LLM which vacancies fit your CV, and sends you the ones that do, with company contacts and a draft cover letter.

```
scan hh.ru + Habr Career + founditgulf + bayt  ->  store in SQLite  ->  LLM matches against CV.txt  ->  find company contacts  ->  send to Telegram
```

The same pipeline then runs over the unread messages of your Telegram groups (optional), with one extra
step first: is this message a vacancy at all?

One run scans everything, sends the matches and a short report to your Telegram, and exits. Cron (or you) starts
it; nothing has to keep running.

## Commands

| Command | What it does |
| --- | --- |
| `python -m hh scan` | Scan now |
| `python -m hh review` | Send the next vacancies judged not matching; `--reset` starts over |
| `python -m hh groups` | List the Telegram groups being read |
| `python -m hh groups add [title, id, @name or link]` | Add a group, channel or bot chat; alone, lists your groups |
| `python -m hh groups remove <id>` | Stop reading a group |
| `python -m hh login` | Log in to hh.ru by hand |

When hh.ru emails a login code during a scan, you get a Telegram message asking for it: reply to that message with
the code. The scan waits 15 minutes.

## Running by hand

To start a run without waiting for cron:

```bash
cd /path/to/vacancy-radar
.venv/bin/python -m hh scan
```

It does the same as a cron run. To also keep the output in the cron log:

```bash
.venv/bin/python -m hh scan 2>&1 | tee -a logs/scan.log
```

A run does not start while another one, by hand or from cron, is still going.

## Setup

You need Python 3.12+, Linux or macOS, a Telegram bot token from [@BotFather](https://t.me/BotFather) and an
OpenAI-compatible LLM endpoint.

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
cp .env.sample .env        # then fill it in
# put your CV as plain text into CV.txt
python -m hh scan
```

To scan every 6 hours, add this with `crontab -e` (use the path of your clone):

```
0 */6 * * * cd /path/to/vacancy-radar && .venv/bin/python -m hh scan >> logs/scan.log 2>&1
```

Create `logs/` first. A lock keeps runs from overlapping; runs missed while the machine is off are not made up.

To read Telegram groups as well, create an app at <https://my.telegram.org/apps> and run
`python -m hh tg-setup` once. It saves the keys to `.env` and logs your account in. Then add groups with
`python -m hh groups add`, or set `TG_FOLDER` to the name of a Telegram folder that holds them.

## Configuration (`.env`)

| Variable | Meaning |
| --- | --- |
| `HH_EMAIL` | Your hh.ru account email |
| `OPENAI_KEY`, `OPENAI_MODEL`, `AI_BASE_URL` | LLM access; the base URL is optional |
| `TG_BOT_TOKEN`, `TG_ADMIN_ID` | The bot, and your numeric Telegram user id |
| `HH_CODE_TIMEOUT` | Seconds a scan waits for the hh.ru login code (default 900) |
| `HH_SCAN_PAGES` | Search result pages per scan (default 10) |
| `HABR_SCAN` | `0` turns off the Habr Career scan (on by default, no login needed) |
| `HABR_SCAN_PAGES` | Habr Career result pages per scan, 25 vacancies each (default 10) |
| `HH_MATCH_LIMIT` | Vacancies judged per run (default 100) |
| `HH_FIND_CONTACTS` | `0` turns off the company contact search |
| `SEARCH_DOH_URL` | DNS-over-HTTPS server for the contact search, for networks whose DNS blocks DuckDuckGo |
| `FG_SCAN` | `0` turns off the founditgulf.com search (no account needed for it) |
| `FG_QUERY` | founditgulf search words (default `python`) |
| `FG_LOCATIONS` | Cities, countries or `Remote`, comma-separated (default: any) |
| `FG_EXPERIENCE` | Years of experience, comma-separated, e.g. `3,4,5` (default: any) |
| `FG_FRESHNESS_DAYS`, `FG_SCAN_PAGES` | Only jobs this recent (default 3), 20 per page (default 10 pages) |
| `BAYT_SCAN` | `1` turns on the bayt.com search (off by default: it gets past the site's bot check by looking like a browser, so bayt.com may block your IP) |
| `BAYT_QUERY`, `BAYT_LOCATIONS` | Search words (default `python`), countries as in the site's URLs (default `uae,saudi-arabia,qatar,oman,bahrain,kuwait`) |
| `BAYT_FRESHNESS_DAYS`, `BAYT_SCAN_PAGES` | 1, 7 (default) or 30 days; result pages per country (default 5) |
| `TG_API_ID`, `TG_API_HASH` | Telegram account access (groups are skipped without them) |
| `TG_FOLDER` | Telegram folder whose groups are read |
| `TG_MAX_AGE_DAYS` | Ignore unread messages older than this (default 7) |
| `TG_MARK_READ` | `0` leaves the messages unread |

Optional: `HH_DB_URL`, `CV_PATH`, `TG_SESSION`.

`.env`, `CV.txt`, `vacancies.db` and `auth/` are git-ignored. `auth/` holds your Telegram session, which
gives full access to the account, so treat it like a password.

## The global Caddy

`caddy/` is optional: it sets up an LLM proxy on a server. One Caddy runs there as a systemd service and is shared by all projects there. This project
contributes one site: a proxy that maps OpenAI-style paths to opencode.ai.

Install or update it on the server (Ubuntu / Debian with Docker), safe to repeat:

```bash
sudo caddy/install.sh
```

The script installs Caddy from its official apt repository, writes the configuration, makes Caddy start
after Docker, and opens the port to containers in ufw.

| File on the server | Content |
| --- | --- |
| `/etc/caddy/Caddyfile` | Only `import /etc/caddy/sites/*.caddy` |
| `/etc/caddy/sites/opencode-proxy.caddy` | The LLM proxy on port 8787, from `caddy/sites/` |

### Using the LLM proxy from another project

From a process on the host, use `http://127.0.0.1:8787/v1`. From a container, map the host name and use
`http://host.docker.internal:8787/v1`:

```yaml
services:
  app:
    extra_hosts:
      - "host.docker.internal:host-gateway"
```

The proxy adds no API key: each client sends its own.

### Adding a site for another project

1. Put a file such as `/etc/caddy/sites/myapp.caddy` on the server.
2. Run `sudo caddy validate --config /etc/caddy/Caddyfile && sudo systemctl reload caddy`.

For a new port:

- Bind it to `127.0.0.1 172.17.0.1` unless it is meant to be public.
- Allow containers through the firewall, once per range (`172.16.0.0/12`, `192.168.0.0/16`):
  `sudo ufw allow proto tcp from 172.16.0.0/12 to 172.17.0.1 port <port>`

If another web server on the host already owns ports 80 and 443 (nginx, for example), Caddy cannot serve
domains on them. Use another port, or proxy to Caddy from that server.

## Project layout

| Path | Content |
| --- | --- |
| `hh/__main__.py` | Command line |
| `hh/scanner.py` | One scan run, the main process |
| `hh/commands.py` | `review` and `groups` |
| `hh/botapi.py` | Telegram Bot API: sending, waiting for the login code |
| `hh/delivery.py` | Sends matches and `review` pages |
| `hh/messages.py` | Message texts |
| `hh/scan.py`, `hh/client.py`, `hh/auth.py` | hh.ru: search, vacancy pages, login |
| `hh/habr.py` | Habr Career: search and vacancy pages |
| `hh/bayt.py` | bayt.com: search and job panels |
| `hh/tg.py`, `hh/tg_setup.py` | Telegram groups (Telethon) and their setup |
| `hh/matcher.py` | LLM: vacancy check, CV match, cover letter |
| `hh/contacts.py` | Company contact search |
| `hh/db.py` | SQLAlchemy models and queries (SQLite) |
| `hh/config.py` | Paths and `.env` loading |
| `caddy/` | Global Caddy config and install script |
| `auto-apply.py`, `test.py` | Older standalone scripts, not part of the package |

## Tests

```bash
pip install -r requirements-dev.txt
pytest
```
