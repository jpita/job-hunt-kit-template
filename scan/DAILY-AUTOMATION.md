# Daily job scan: how it runs

`scan/daily-agent.sh` runs every step. No agent follows this file; it explains the run.
All state and output is in `me/scan/`.

## Steps

1. `discover.py` and `scan.py --slice`. No browser.
2. Start `chrome_bridge.py` and `chrome_pump.sh`. If Chrome does not connect, the run records a failure and stops.
3. `harvest.py`: each query in `GOOGLE_QUERIES` × Lever, Greenhouse and Ashby. One result page per query, never pagination.
4. `google_scan.py`, `verify.py`, `gmail_check.py` (if `GMAIL_CHECK`), `scan_agent.py review`.
5. `report.py`, `notify.py`, the daily record.

A few hours later `watchdog.py` shows a Mac notification if today's run is missing or failed. Rerun with `scan/daily-agent.sh`.

## Chrome

- Pages load in your real Chrome profile through the Claude in Chrome extension. The claude CLI is needed whichever provider reviews postings.
- `chrome_pump.sh` runs short `claude -p --chrome` sessions on Haiku. The model only opens pages; it never reads them.
- The bridge redirects the tab to each page. The page posts its own text back to the bridge as a form. Chrome blocks `fetch()` to 127.0.0.1 behind a local network prompt; a form post is not blocked.
- Pacing lives in the bridge: 6 to 10 s between any two loads, 15 to 22 s on the same site, 20 to 30 s between Google queries.
- A site that shows a challenge page is skipped for the rest of the run.
- Google `/sorry/` stops the harvest and records `google served /sorry/`.
- `CHROME_DEVICE` and `CHROME_PROFILE_EMAIL` in `me/search.py` pin the Chrome and check its account.
- Log: `me/scan/chrome-pump.log`.

## Harvest checkpoints

- `me/scan/google-harvest/<start-seconds>/<n>.json`, one per query.
- A rerun on the same day resumes at the first missing page.
- `me/scan/harvest-YYYY-MM-DD.json` is written only when every page is saved.
