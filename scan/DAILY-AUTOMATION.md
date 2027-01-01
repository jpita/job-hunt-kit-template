# Daily job scan: how it runs

`scan/daily-agent.sh` runs every step. No agent follows this file; it explains the run.
All state and output is in `me/scan/`.

## Steps

1. `old_links.py --apply` if `KEEP_LINKS_DAYS` is set, then private `me/sources/*.py`, then `scan_agent.py --snapshot` when the classify skill is present.
2. `discover.py` and `scan.py --slice`. No browser.
3. `claude_login.py` reads `claude auth status` and records a `login` run.
4. `linkedin_scan.py` if `LINKEDIN_SCAN` is on. It uses the signed-in Chrome profile. It reads the feed only if `LINKEDIN_FEED` is on.
5. `harvest.py`: each query in `GOOGLE_QUERIES` × Lever, Greenhouse and Ashby, in the signed-in Chrome profile. One result page per query, never pagination. Listing cards in `LISTING_CARDS` run after Google.
6. `google_scan.py`, `verify.py`, `reported_check.py` (if `REPORTED_CHECK`), then the posting review. Board APIs stay HTTP. Posting pages use the signed-in Chrome profile.
   - With the job-classify skill at `CLASSIFY_SKILL`: `scan_agent.py --since`.
   - Without it: `scan_agent.py review`.
7. `report.py`, `notify.py`, the daily record, then `cleanup_work.py`.

`old_links.py` removes a link with its saved review and page text, `KEEP_LINKS_DAYS` days after it was saved.

- Links that you marked, rated or reported stay.
- At most 100 links that are still advertised go in one run, because each can come back and need a review.
- A copy of the removed records is in `me/scan/work/old-links/` for seven days, then in the Trash.
- `python3 scan/old_links.py` only counts.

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
- A review never replaces the text, title or location that a scan saved.
- A board read that saves text the review already read in full keeps the review. One added or changed line starts a new review.
- A saved exclusion stands while every line it quoted is in the saved text. No page is read.
- A saved exclusion also stands when the rules exclude the new text.
- The page of every job is read in Chrome once. Only a job with the wrong title, or one a saved review calls the wrong role, is reviewed from its saved text first. Its page is read when that text does not confirm the wrong role.
- A page that does not open is tried again at the end of the run. After that the job waits under Awaiting review with the reason. A page that shows no posting in 3 reads stays there too.
- `places.py` settles the place from the page with no model call, after the review:
  - A place abroad and no offer of remote work is Wrong country.
  - A job marked remote in a place on your list, or in a `REMOTE_COUNTRIES` country, is a match. A posting that asks for residence or work authorization in that country is not.
  - A remote job that names another market is in Other hiring locations. Location unclear is for a page that gives no place.
- Each run applies the same rules to the reviews already saved. It copies the changed files to `before-place-rules/` in the run folder first, and it never changes a job you marked.
- The queue puts 4 saved-text reviews after each review that needs a page, so they do not wait behind the page reviews. Measured on 29-12-2026: a saved-text review takes 4.3 s, a page review 34 s. The page wait itself did not get shorter (18 s).
- The review step asks Chrome for the page of the job in hand and of the next job that needs one. Chrome loads the next page while the model reviews the job in hand. A run with `--browser-limit` asks for no page ahead.
- A company page that shows a Greenhouse job in a frame has no job text of its own. The page script reports the board of the frame, and the reader takes the job text from the board record of that job id. A record that is not that job leaves the page text as it is.
- The Chrome session reads a page that redirects to another site. It ran no script on such a page in the review step of 29-12-2026, 22:23 BRT, and the page got no result.
- A page that the model reads as not the full posting is closed when the company board proves the job is removed. If not, the job stays queued.
- A Teamtailor job on the employer's own domain is removed when the same job path says `This position is no longer active`. A LinkedIn job is closed when the page says `Not currently accepting applications`, or `Job id provided may not be valid or the job posting has been removed.` on a short page.
- When the model calls a page that was read in full `partial`, the review step asks it once more: partial is for a job list, an application form, a sign-in page or a snippet. A full posting with no stated location is `live` with the location unclear.
- A job whose page Chrome read 3 times with no full posting, and with no proof of closure, goes to `Worth a glance` with the reason `The page did not show the full posting in 3 reads.` It leaves the queue.
- An Airbnb job page that answers 404 with `We can't seem to find the page you're looking for.` is a removed job.
- A Greenhouse link that gives Chrome no page is closed when the company board no longer lists the job and its record returns 404 or 410. If not, the job stays queued.
- A Lever, Workable or Breezy link that ends in `/apply` is the application form. Chrome opens the job page above it.
- A failed review asks Chrome for one screenshot of the job page. Chrome opens the page again and the review step saves the picture as `screenshot.jpg` in the audit folder of the job, with `screenshot.json`.
- The review step saves each screenshot when Chrome answers, during the step. `screenshot.json` has the time Chrome took it. Two failed jobs on one page share one request.
- The review step waits at most 45 s for each screenshot not yet answered at the end, and at most 180 s in all. A run with `--browser-limit` asks for no screenshot.
- Each review step with a failure writes `failures.html` and `failures.json` in its `agent-checks/<run>` folder: job link, result, reason, the page text Chrome read, and the screenshot.
- The link check does not open a Greenhouse, Lever or Ashby job in Chrome when the board API lists it and gives a page on the board's own site. Chrome reads the other jobs.
- One row of the link check has 300 s. A page that waits for its turn does not stop a session that still reads other pages.
- The run tries the report server for up to 30 s at the end. It opens the file only when the server does not answer.
- The link check stops after 12 rows in a row with no Chrome session. Those rows keep their place for the next run, and the step is reported as failed.
- The saved-text reviews of the next 4 jobs run at the same time. `JOBKIT_REVIEW_AHEAD` sets the number. Results are saved one job at a time, in queue order.
- A usage limit of Codex or Claude moves the run to the other installed model once. A second limit pauses the run.
- The run summary counts these reviews as `no_page_read`. Each result records `read_and_model_seconds` and `save_seconds`.
- The report shows the job title when a row holds the tab title of a Greenhouse or Ashby page.
- The same rule cuts `Job Page | ` from a Gupy title and ` - <employer> Careers` from a Workday title. A Rippling title with the board name takes the job title from the first lines of the saved text.
- A Rippling job link that opens the employer's job list is a removed posting, with or without the removal notice.
- A review saved before 23 Dec 2026 has no scan text. It takes its first scan text on the same proof. Without that proof, one review settles it.
- A positive review whose saved text changed is queued for a new review.
- A new link at the same company with the same text takes the saved review. A Won't mark also covers that link.
- An exclusion needs a quote that is in the posting. The check ignores case, spacing and punctuation. An exclusion the older check turned down is judged again once.
- A `notqa` verdict with a verified quote stands, also when the posting names test tools. A job that the older tool rule put back on the list is judged again once.

## Chrome sessions and tabs

- A page whose result Chrome blocks or cuts fails at once with a reason. The session goes to the next page.
- A page with no result fails 20 s after the session asks for the next page.
- `me/scan/chrome-tabs.json` records each open session and its tab.
- At a deadline the step asks the session to close its tab and waits up to 40 s. Then it stops the session processes and closes the recorded tab.
- The run closes leftover tabs at its start and at its end.
- Only a recorded tab is closed, and only while it shows a site that the session opened.
- `scan/daily-agent.sh --check tabs` confirms that the run may list and close Chrome tabs. macOS asks for the Automation permission one time.
- `python3 scan/chrome_tabs.py --stop-all` stops every recorded session and closes its tab.
- A session that holds one page for 90 s with no result is replaced by a new one, at most 3 times in a step. This also applies to the Google and LinkedIn session.
- A failed Claude login stops the session at once with the reason `Claude is not logged in. Run \`claude auth login\` in a terminal.`
- The link check stops when 12 rows in a row have a reason that ends a Chrome run: no login, a Claude limit, sessions that end at once, no browser, the wrong profile.
- The pump log has the exit status of each Claude session.
- A result is saved only for the page that the session had open. A late result of an earlier page is dropped.
- A large page keeps its links first: the body is cut to 12000 characters before any link is cut. A cut page has `truncated` and `links_total`.
- The session stops for a Claude limit only when Claude itself reports the error.
- The pump starts Chrome when it is not open.
- Verify checks the rows with the oldest check first. It starts no new row after 3000 s. The rest come first in the next run.
- A page that Chrome did not read keeps its earlier link result. The entry records the attempt in `tried`.
- With no earlier result, the page is saved as unknown with the reason. It is never saved as a broken link.
- Verify records a failed run when 3 or more rows have no result and they are more than half. The step then fails.
- A row whose page Chrome did not read is saved with the reason, also on a board with no API.
- The posting review starts no new review after 3000 s. One review has 330 s.
- The daily scan job runs at standard priority. At background priority the save of one review takes 4 times as long (3.9 s and 16.3 s, measured 28-12-2026). An agent installed before that date keeps background priority until `scan/install-launchd.sh` is run again.
- Session log: `me/scan/chrome-pump.log`. One trace per session: `me/scan/chrome-pump-*.jsonl`, kept 7 days.

## Harvest checkpoints

- `me/scan/google-harvest/<start-seconds>/<n>.json`, one per query. A page with no job link is not saved.
- A rerun on the same day reads only the missing pages.
- `me/scan/harvest-YYYY-MM-DD.json` holds the links of every saved page. `failed_searches` lists the queries that failed.
- A listing with unread cards saves no checkpoint and keeps its read links. With 3 or more unread cards that are more than half, `failed_listings` names it and the Google run is recorded as failed (exit 4).
- One failed query does not stop the others. Three failed queries in a row stop the reading.
- Exit 4: saved but incomplete. `google_scan.py` judges the links and the Google run is recorded as failed.
- Exit 3: Google blocked. `google_scan.py --all-known` judges the saved links, then the open known jobs, oldest check first.
- That refresh saves every 10 rows, stops at 3000 s and is recorded as a failed Google run.

## Saved results

- A Google row whose page cannot be read keeps its saved content and gets `read_failed` and `read_error`.
- A Google job closed with proof is checked again through the board API only.
- A board link missing from its board is closed, also when the same title is live under another link. `moved_to` names that link.
- A closed link check stays until a later check reads the job as live. A live check expires after 7 days.
- `scan.py --slice` also reads boards not read for over 7 days. It starts no new board after 2100 s.
- A link that the board still lists, with a title outside the role filter, is closed with `still_listed` and `title_outside_role_filter`.
- `me/scan/boards-gone.json` has the first day each board answered 404. A board that answers 404 again 7 or more days later has its open jobs closed with `board answers 404 since <date>`. A job opens again when the board answers and lists it.
- A Google job that closed keeps its place, pay and other link.
- `me/scan/runs.json` keeps the last 400 runs of each kind, and the last 20 `report` runs.
- The posting review also queues every open, unmarked job with no saved review.
- Queue order: jobs that no rule excludes, then jobs not from an aggregator, then jobs with no saved review, then jobs with fewer page reads, then open jobs. In each group, newest first.
- Every fourth review goes to the job that waited longest. A conflicting review is saved as Worth a glance.

## Failed steps

- A Claude login that ended fails the daily run. The health banner shows `Claude login` first. A login that ends in under 3 days is a warning.
- `scan/daily-agent.sh --check login` reads the login state.
- The board scan fails when fewer than half of its boards answered. A day with no board due does not fail.
- The reported job check fails when the read of 3 or more jobs raised an error and they are more than half.
- A page that answers with an HTTP error does not count for the 3 reads.
- A step that failed keeps the reason that the step recorded.
- The LinkedIn run record is in English.
- LinkedIn fails when a search or the feed fails, or when it finds under half of the best run of the last 7 days.
- The posting review fails on an error, a paused provider, or 3 or more failed reviews that outnumber the finished ones. A backlog alone does not fail the daily run. `scan_agent.py review` uses the same rule.
- The health banner and the failure notification list every source that recorded a run. More than 50 jobs waiting for review is a warning.
- The run lock holds the process id and when that process started.

## Report server

- `serve.py` starts itself again when one of its code files or `me/search.py` changed. It waits until the newest change is 2 s old and every changed file compiles.
- An input saved during a report build starts one more build.
- A browser that closed the connection is one line in `serve.err.log`.
