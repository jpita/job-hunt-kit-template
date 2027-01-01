# Job scan

Finds remote jobs that fit you, every day, and shows them on one page.

## What it does

- Reads the public job boards (Ashby, Greenhouse, Lever) of about 900 companies.
- Reads a seventh of the boards each day, so each board refreshes weekly.
- Finds new boards through GitHub code search (`discover.py`, needs `gh` logged in).
- Searches Google for more job pages in the signed-in Chrome profile, one result page per query, with paced page loads.
- Sorts every job into lists: Clean, Worth a glance, One level down, Wrong kind of role, Wrong country.
- Never deletes a job. It only moves it between lists.
- Sends a macOS notification only when there is a new job worth reading, or a scan failed.

## Requirements

- macOS.
- Python 3 (standard library only).
- Google Chrome, signed in, with the Claude in Chrome extension.
- Claude Code or Codex CLI to review postings, chosen during setup. If that model hits a limit, the scan tries the other CLI, then pauses and says so.
- Optional: `gh` CLI, logged in, for board discovery.

## Set up

1. Run `./setup.sh` at the repo root and select your scanner provider and model.
2. Edit `me/search.py`. Each key has a comment. Set your role, level, places and queries.
3. Try it: `python3 scan/scan.py --slice`, then `python3 scan/report.py`.
4. Run `python3 scan/serve.py`. It opens the report at `http://127.0.0.1:<PORT>`. Port 8777 is the default. The buttons cannot save when you open the file itself.
   Stop it with Ctrl+C before you load the daily schedule, which starts its own server on the same port.

## Daily schedule

- `scan/install-launchd.sh` writes three launchd agents (scan, watchdog, report server) and prints the load commands.
- `scan/install-launchd.sh --load` also loads them.
- `HOUR=7 MINUTE=30 scan/install-launchd.sh` sets the daily time. Default is 08:12.
- The daily agent runs `scan/daily-agent.sh`. The server keeps the report live on `http://127.0.0.1:<PORT>`.
- The watchdog runs 4 hours later and shows a notification if the scan did not finish clean. Change it with `WATCH_HOUR`.
- How a run works, step by step: `scan/DAILY-AUTOMATION.md`.

## Manual commands

| Command | Does |
|---|---|
| `python3 scan/scan.py --slice` | Read today's seventh of the boards |
| `python3 scan/scan.py` | Read every board (slow) |
| `python3 scan/scan.py --board greenhouse:slug` | Read only one tracked board |
| `python3 scan/discover.py` | Add new boards to `me/scan/companies.txt` |
| `python3 scan/report.py` | Rebuild the report |
| `python3 scan/serve.py` | Serve the report, so your marks save |
| `python3 scan/rejudge.py --dry` | Show what a change to `me/search.py` moves |
| `python3 scan/rejudge.py` | Apply it |
| `python3 scan/notify.py --dry` | Show what the notification would say |
| `python3 scan/chrome_tabs.py --stop-all` | Stop every scan session in Chrome and close its tab |
| `scan/daily-agent.sh --check tabs` | Confirm that the scan may list and close Chrome tabs |
| `scan/daily-agent.sh --check login` | Confirm that the Claude CLI is logged in, and see the day the login ends |

## Choose the scanner agent

Run `./setup.sh` from the kit root to choose Claude Code or Codex and enter a model ID. Press Enter at the model prompt to use that CLI’s default. Existing installations can run the same setup. After switching providers, rerun `scan/install-launchd.sh --load` if you use the daily schedule.

The selected agent reviews open postings against `me/preferences.md`, after link verification. If `CLASSIFY_SKILL` points to a job-classify skill, the daily run uses that skill instead. It uses saved posting text when available. Missing text is read from the board API or the signed-in Chrome profile. The dashboard shows the resulting category, reason, and a quotation. Unreadable postings and failed reviews stay visible for retry. Run `python3 scan/scan_agent.py review` for a manual review. The first run can review the existing backlog. Later runs reuse completed reviews until the posting, preferences, provider, or model changes.

## Verify links

The daily scan rechecks links in Clean, Worth a glance, and One level down. It checks public posting pages and supported board APIs. A working replacement opens from the job title. Inconclusive checks leave the job available for review and keep the earlier result. To preview the results without saving them, run `python3 scan/verify.py --bucket clean --dry-run`. Use `--all` to check every open row. Rows with the oldest check go first. With `--budget SECONDS` no new row starts after that time, and the next run starts with the rest.

The dashboard sorts each list when you click a column heading. Applied, Won't apply and reopen cover every link of a grouped role, and every link that has the posting number of the same job site. A click moves only that job, and the page offers undo. The report is not built again: the server puts your marks on the last report when a page loads. The page keeps a mark and sends it again until the server saves it. A job returns to its list only when the server refuses the mark, and the page then shows the reason. A posting whose link is spelled in several ways shows once. High salary ads shows eligible roles whose advertised annual range exceeds `SALARY_THRESHOLD_USD` in `me/search.py` (default US$90,000). Those roles show only there. Open **Salary-disclosing company boards** to see which boards published pay and when they were checked.

## Optional features

Each one is off until you turn it on in `me/search.py`.

| Key | What it does |
|---|---|
| `LINKEDIN_SCAN = True` | Reads the LinkedIn searches in `LINKEDIN_SEARCHES` in the signed-in Chrome profile. |
| `LINKEDIN_FEED = True` | With `LINKEDIN_SCAN`, also reads hiring posts in your LinkedIn feed. It opens the menu of a post and clicks **Embed this post** to get its link. |
| `REPORTED_CHECK = True` | Rechecks the jobs you reported as being in the wrong list, once a day. |
| `SHARE_EMAIL = True` | After a clean run, queues a short email about new jobs to `SHARE_EMAIL_TO`. `install-launchd.sh` adds the sender agent. |
| `GOOGLE_ROLES` | Adds one Google search per extra job site, plus salary searches. |

## Private sources

- Put your own job source scripts in `me/sources/`. Git ignores them.
- The daily run runs every `me/sources/*.py` first, with `scan/` on the Python path.
- Each script writes `me/scan/sources/<name>.json`: a dict of job URL to a row with `company`, `title`, `url`, `loc`, `posted`, `first_seen`, `bucket`, `hard`, `soft`.
- The report shows those rows in the list named by `bucket`. Give that bucket a title in `EXTRA_SECTIONS`.

## Where output lands

- Everything is in `me/scan/`: seen jobs, your marks, logs, `report.html`.
- `me/` is gitignored. Nothing personal goes into git.
- Scanner state and reports use atomic replacement, so an interrupted write
  does not leave a truncated JSON or HTML file.
- Google results replace the saved snapshot only when at least half of the
  current URLs can be read. A smaller batch records a failure and preserves
  the last useful snapshot.

## Tune the search

- Too many wrong jobs in Clean: tighten `TARGET_TITLE` or add words to `EXCLUDE_TITLES`.
- Good jobs in "Wrong kind of role": widen `ROLE_GATE`.
- Good jobs in "Wrong country": add the place to `HOME_PLACES` or its code to `HOME_COUNTRY_CODES`.
- After each change, run `python3 scan/rejudge.py --dry`, then `python3 scan/rejudge.py`.
- In the report, "wrong list" reports go to `me/scan/rule-reports.json`. Ask your agent to read them and fix `me/search.py`.
