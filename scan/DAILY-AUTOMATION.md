# Daily job scan: how it runs

`scan/daily-agent.sh` runs every step. No agent follows this file; it explains the run.
All state and output is in `me/scan/`.

## Steps

1. Private `me/sources/*.py`, then `scan_agent.py --snapshot` when the classify skill is present.
2. `discover.py` and `scan.py --slice`. No browser.
3. `linkedin_scan.py` if `LINKEDIN_SCAN` is on. It uses the signed-in Chrome profile.
4. `harvest.py`: each query in `GOOGLE_QUERIES` × Lever, Greenhouse and Ashby, in the signed-in Chrome profile. One result page per query, never pagination. Listing cards in `LISTING_CARDS` run after Google.
5. `google_scan.py`, `verify.py`, `gmail_check.py` (if `GMAIL_CHECK`), `reported_check.py` (if `REPORTED_CHECK`), then the posting review. Board APIs stay HTTP. Posting pages use the signed-in Chrome profile.
   - With the job-classify skill at `CLASSIFY_SKILL`: `scan_agent.py --since`.
   - Without it: `scan_agent.py review`.
6. `report.py`, `notify.py`, the daily record, then `cleanup_work.py`.

A few hours later `watchdog.py` shows a Mac notification if today's run is missing or failed. Rerun with `scan/daily-agent.sh`.

## Chrome

- Page reads use the signed-in Chrome profile through Claude in Chrome.
- The page script returns body, links, JSON-LD and status. Listing harvest reads those links.
- LinkedIn uses that same signed-in Chrome profile.
- Google, verify and review steps have deadlines. A stalled verify does not skip review.
- Pacing: 6 to 10 s between any two loads, 20 to 30 s between Google queries.
- Google `/sorry/` stops the Google queries and records `google served /sorry/`. Listing pages still run. Known Google jobs are rechecked from saved history.
- If the review model hits a limit, the other CLI is tried. If both are limited, remaining jobs stay pending with `Review paused`.
- A saved review stands for the page text that was reviewed and for the text the scans saved at that time. A job is queued again only when a scan saves new text.
- A review saved before 23 Dec 2026 has no scan text. One page read with the same page text settles it, with no model call.

## Chrome sessions and tabs

- A page whose result Chrome blocks or cuts fails at once with a reason. The session goes to the next page.
- A page with no result fails 20 s after the session asks for the next page.
- `me/scan/chrome-tabs.json` records each open session and its tab.
- At a deadline the step asks the session to close its tab and waits up to 40 s. Then it stops the session processes and closes the recorded tab.
- The run closes leftover tabs at its start and at its end.
- Only a recorded tab is closed, and only while it shows a site that the session opened.
- `scan/daily-agent.sh --check tabs` confirms that the run may list and close Chrome tabs. macOS asks for the Automation permission one time.
- `python3 scan/chrome_tabs.py --stop-all` stops every recorded session and closes its tab.
- A session that holds one page for 90 s with no result is replaced by a new one, at most 3 times in a step.
- A result is saved only for the page that the session had open. A late result of an earlier page is dropped.
- A large page keeps its links first: the body is cut to 12000 characters before any link is cut. A cut page has `truncated` and `links_total`.
- The session stops for a Claude limit only when Claude itself reports the error.
- The pump starts Chrome when it is not open.
- Verify checks the rows with the oldest check first. It starts no new row after 3000 s. The rest come first in the next run.
- A page that Chrome did not read is saved as unknown with the reason. It is never saved as a broken link.
- Session log: `me/scan/chrome-pump.log`. One trace per session: `me/scan/chrome-pump-*.jsonl`, kept 7 days.

## Harvest checkpoints

- `me/scan/google-harvest/<start-seconds>/<n>.json`, one per query.
- A rerun on the same day resumes at the first missing page.
- `me/scan/harvest-YYYY-MM-DD.json` is written only when every page is saved.
