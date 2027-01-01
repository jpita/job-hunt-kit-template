#!/usr/bin/env python3
"""Re-check rows the scanners have not looked at recently, one job at a time.

scan.py only learns a posting closed when its board comes round again, and the
rotation gives each board a weekly slot. So a row can sit in a live bucket for
a week after the job is gone. This asks about one posting directly.

It also repairs the link. A Greenhouse board can publish its jobs on the
company's own careers domain, and that URL rots while the posting stays open.
A replacement link is saved alongside the original so marks and history survive.

  python3 verify.py --bucket level
  python3 verify.py --all
"""
import argparse, datetime, fcntl, json, re, sys, time
import concurrent.futures as cf
from contextlib import ExitStack
from pathlib import Path
from queue import SimpleQueue
import urllib.request
from urllib.parse import urlsplit

import google_scan as g
import chrome_bridge
import config
import report
import runlog
from run_limited import LinkWorker, serve_links
from posting_url import posting_url
import storage

HERE = config.STATE
RESULTS = HERE / "link-checks.json"

GH_JID = re.compile(r"[?&]gh_jid=(\d+)")
# The page of a Greenhouse job that an employer shows in a frame.
EMBED = "/embed/job_app"
PATH_ID = re.compile(r"/(?:jobs/)?([0-9a-f]{8}-[0-9a-f-]+|\d{4,})(?:[/?#]|$)")


def board_of(row):
    """(source, slug, job id) for a row, whatever host its URL is on.

    The URL is not enough: a Greenhouse board served from the company's own
    domain has no board host and no /jobs/ path, only a gh_jid parameter.
    """
    url = row["url"]
    p = g.parse(url)
    if p:
        return p
    jid = GH_JID.search(url)
    if jid:
        return "greenhouse", row.get("company", ""), jid.group(1)
    src = row.get("src") or ""
    m = PATH_ID.search(url.split("?")[0])
    if src in g.FETCH and m and row.get("company"):
        return src, row["company"], m.group(1)
    return None


class Unread(Exception):
    """Chrome did not read the page. That says nothing about the link."""


def link_works(url, jid):
    """True when the URL serves that posting's own page, redirects included."""
    status, final, page, unread = g.page_state(url)
    if unread:
        raise Unread(f'link not checked: {unread}')
    if status != 200:
        return False
    # Landing on a board root, with or without an error flag, is not the
    # posting. Greenhouse marks it; Ashby serves its normal shell and says so
    # only in the page data.
    if "error=true" in final or re.search(r'"posting"\s*:\s*null', page):
        return False
    if urlsplit(url).path == EMBED:
        # Chrome gives this address without its job id. A removed job opens the list of jobs instead.
        return urlsplit(final).path == EMBED and "<title>Job Application for " in page
    return jid in final


def on_board_page(job, jid, url):
    """True when the board API lists the job and says its page is on the board's own site.

    Such a page opens as long as the API lists the job, so Chrome is not needed. A job that
    the board shows on the employer's site can have a dead link, so Chrome reads that one.
    """
    hosts = [(urlsplit(link).hostname or "").lower() for link in (url, (job or {}).get("board_url") or "")]
    return (all(host.endswith((".greenhouse.io", ".lever.co", ".ashbyhq.com")) for host in hosts)
            and jid in url and jid in job["board_url"])


def working_link(src, slug, jid, current):
    """The first link that actually opens the posting, or "" when none does."""
    if link_works(current, jid):
        return current
    if src == "greenhouse":
        tries = [f"https://job-boards.greenhouse.io/{slug}/jobs/{jid}",
                 f"https://job-boards.greenhouse.io{EMBED}?for={slug}&token={jid}"]
    elif src == "lever":
        tries = [f"https://jobs.lever.co/{slug}/{jid}"]
    else:
        tries = [f"https://jobs.ashbyhq.com/{slug}/{jid}"]
    for u in tries:
        if u != current and link_works(u, jid):
            return u
    return ""


def closure_evidence(row, page=None):
    """Require a current board or explicit removal; access failures prove nothing."""
    original = posting_url(row['url'])
    url = original if board_of({**row, 'url': original}) else posting_url(row.get('alt_url') or original)
    parts = urlsplit(url)
    board = board_of({**row, 'url': url})
    try:
        if board and board[0] == 'greenhouse':
            _, slug, jid = board
            endpoint = f'https://boards-api.greenhouse.io/v1/boards/{slug}/jobs'
            # Corroborate Chrome against the board API independently of the browser session.
            data = g.public_json(endpoint)
            jobs = data.get('jobs') if isinstance(data, dict) else None
            if (not isinstance(jobs, list) or data.get('meta', {}).get('total', len(jobs)) != len(jobs)
                    or any(str(job['id']) == str(jid) for job in jobs)):
                return None
            status, _, _ = g.public_page(endpoint + '/' + jid)
            if status in (404, 410):
                return dict(current_board_url=endpoint, current_board_read=True,
                            target_absent=True, posting_removed=True, posting_status=status)
        elif (parts.hostname or '').endswith('.myworkdayjobs.com'):
            path = parts.path.split('/')
            board_name = path[path.index('job') - 1]
            slug = path[-1]
            reqid = re.sub(r'(?<=\d)-\d+$', '', slug.rsplit('_', 1)[-1])
            if not re.fullmatch(r'[A-Za-z0-9-]*\d[A-Za-z0-9-]*', reqid):
                return None
            endpoint = (f'https://{parts.hostname}/wday/cxs/'
                        f'{parts.hostname.split(".")[0]}/{board_name}')
            observed = urlsplit(posting_url((page or {}).get('resolved_url', '')))
            explicit = (page and page.get('verified_navigation')
                        and parts.hostname == observed.hostname
                        and parts.path.rstrip('/') == observed.path.rstrip('/')
                        and "The page you are looking for doesn't exist." in page.get('body', ''))
            if not explicit and g.public_page(endpoint + '/job/' + slug)[0] not in (404, 410):
                return None

            def search(text):
                request = urllib.request.Request(endpoint + '/jobs',
                    data=json.dumps(dict(appliedFacets={}, limit=20, offset=0, searchText=text)).encode(),
                    headers={**g.UA, 'Content-Type': 'application/json'})
                with urllib.request.urlopen(request, timeout=25) as response:
                    return json.load(response)

            absent, current = search(reqid), search('')
            if absent.get('total') != 0 or absent.get('jobPostings') != [] or not current.get('jobPostings'):
                return None
            control = current['jobPostings'][0]
            control_id = re.sub(r'(?<=\d)-\d+$', '', control['externalPath'].rsplit('_', 1)[-1])
            if not re.fullmatch(r'[A-Za-z0-9-]*\d[A-Za-z0-9-]*', control_id):
                return None
            found = search(control_id)
            if not any(job.get('externalPath') == control['externalPath'] for job in found.get('jobPostings', [])):
                return None
            return dict(current_board_url=endpoint + '/jobs', current_board_read=True,
                        requisition=reqid, target_absent=True, posting_removed=True,
                        control_requisition=control_id,
                        quote="The page you are looking for doesn't exist." if explicit else 'Posting API returns 404/410')
        elif parts.hostname == 'ats.rippling.com':
            status, final, body = ((page.get('http_status'), page.get('resolved_url', ''), page.get('body', ''))
                                   if page else g.fetch_page(url))
            company = re.match(r'^/(?:[a-z]{2}(?:-[a-z0-9]{2,4})?/)?([^/]+)/jobs/', parts.path, re.I)
            destination = urlsplit(final)
            name = (destination.hostname or '').removesuffix('.applytojob.com')
            if (status == 200 and company and destination.hostname == name + '.applytojob.com'
                    and company[1].lower() in (name, name + '-software', name + '-careers')
                    and destination.path.rstrip('/') == '/apply'
                    and 'There are no open positions at this time.' in body):
                return dict(current_board_url=final, current_board_read=True, target_absent=True,
                            posting_removed=True, quote='There are no open positions at this time.')
            # The link of a removed job opens the employer's own job list.
            listed = re.match(r'^/(?:[a-z]{2}(?:-[a-z0-9]{2,4})?/)?([^/]+)/jobs/?$', destination.path, re.I)
            sentence = re.search(r'Here are our current job openings\.|\b\d+ roles? across\b', body)
            if (status == 200 and company and listed and destination.hostname == 'ats.rippling.com'
                    and listed[1].casefold() == company[1].casefold()
                    and re.search(r'/jobs/[0-9a-f-]{16,40}(?:/|$)', parts.path, re.I) and sentence):
                return dict(current_board_url=final, current_board_read=True, target_absent=True,
                            posting_removed=True, quote=sentence[0])
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        pass
    return None


def removal_proof(url):
    """What the posting's own page says when the posting is gone. A redirect is not proof."""
    status, final, page = g.fetch_page(url)
    requested, resolved = urlsplit(url), urlsplit(final)
    if (status == 200 and requested.hostname == resolved.hostname == "jobs.ashbyhq.com"
            and requested.path.rstrip("/") == resolved.path.rstrip("/")
            and re.search(r'"posting"\s*:\s*null', page)):
        return {"page_read_closed": True, "url": final, "quote": '"posting": null'}
    if g.desktop_removed(url, final):
        return {"page_read_closed": True, "url": final, "quote": "explicit removal message"}
    return None


def read_page(url, slug):
    """g.read_page, where a page that Chrome did not read raises Unread."""
    state, found = g.read_page(url, slug)
    if state == "unknown":
        # The answer of the read above. A stopped session answers at once.
        unread = g.page_state(url)[3]
        if unread:
            raise Unread(f'link not checked: {unread}')
    return state, found


def check(row):
    """Return the status, working link and closure evidence for one row.

    The board API and the public page are asked separately, and the link is
    resolved once: a posting can be live with a dead link, and a link that
    opens can outlive the API entry, so neither answer alone decides.
    """
    row = {**row, "url": posting_url(row["url"])}
    b = board_of(row)
    if not b:
        state, _ = read_page(row["url"], row.get("company", ""))
        if state == "live":
            return "live", row["url"], None
        evidence = closure_evidence(row)
        return ("closed" if evidence else "unknown"), "", evidence
    src, slug, jid = b
    if src not in g.FETCH:
        job = g.fetch_public(slug, jid, row['url'])
        if job and job.get('title') and job.get('body'):
            return 'live', row['url'], None
        state, _ = read_page(row['url'], slug)
        evidence = closure_evidence(row) if state != 'live' else None
        return ('closed' if evidence else state), row['url'] if state == 'live' else '', evidence
    try:
        job = g.FETCH[src](slug, jid, row["url"])
        on_api = bool(job)
        if on_board_page(job, jid, row["url"]):
            return "live", row["url"], None
        link = working_link(src, slug, jid, row["url"])
    except Unread:
        raise
    except Exception:
        return "unknown", "", None
    if on_api or link:
        return "live", link, None
    state, _ = read_page(row["url"], slug)
    evidence = closure_evidence(row)
    if evidence:
        return 'closed', '', evidence
    if state == "closed":
        if g.fetch_page(row["url"])[0] in (404, 410):
            return "closed", "", {"page_read_closed": True}
        evidence = removal_proof(row["url"])
        if evidence:
            return "closed", "", evidence
    return "unknown", "", None


def oldest_first(rows, saved):
    """Rows never checked come first, then the oldest attempt.

    A run that stops at its time budget then starts the next run where it stopped.
    A row that timed out waits its turn like any other, so it cannot use every budget.
    """
    def last_attempt(row):
        entry = saved.get(row["url"], {})
        return entry.get("tried") or entry.get("date", "")

    return sorted(rows, key=last_attempt)


# One row can need several page loads, and each one waits behind the pages of the other workers.
# Measured on 31 Dec 2026: 16 to 25 s for each page with 4 workers, so 64 to 100 s for one load of a row.
ROW_SECONDS = 300


# This many rows in a row with no Chrome session end the link check. The rest wait for the next run.
CHROME_GONE_ROWS = 12


# This many rows with no result, and more than half of the run, fail the step.
UNKNOWN_FAILS = 3


def chrome_gone(reason):
    return chrome_bridge.NO_CALLS in reason or chrome_bridge.GONE in reason or chrome_bridge.lost(reason)


def checked(row):
    """check(), and whether the row asked Chrome for a page."""
    before = g.page_read.asked
    return [*check(row), g.page_read.asked > before]


def gone_in_a_row(gone, result):
    """A row that did not ask Chrome for a page says nothing about the session."""
    if chrome_gone(result[3]):
        return gone + 1
    return gone if result[5:] == (False,) else 0


def check_rows(rows, stop_at=None):
    # Reuse Chrome sessions and let an available worker take the next posting.
    available = SimpleQueue()

    def read(row):
        worker = available.get()
        try:
            request = {key: row[key] for key in ('url', 'company', 'src', 'alt_url') if key in row}
            status, link, evidence, *chrome = worker.request(request)
            return (status, link, evidence, "", False, *chrome)
        except TimeoutError as error:
            return "unknown", "", None, str(error), True
        except (OSError, ValueError) as error:
            return "unknown", "", None, str(error), False
        finally:
            available.put(worker)

    if not rows:
        return
    chrome_bridge.ensure_pages()
    with ExitStack() as stack:
        workers = min(4, len(rows))
        for _ in range(workers):
            available.put(stack.enter_context(LinkWorker(Path(__file__).resolve(), seconds=ROW_SECONDS,
                                                         prepare=chrome_bridge.keep_pages)))
        executor = stack.enter_context(cf.ThreadPoolExecutor(workers))
        pending = {executor.submit(read, row): row for row in rows[:workers]}
        remaining = iter(rows[workers:])
        gone = 0
        while pending:
            done, _ = cf.wait(pending, return_when=cf.FIRST_COMPLETED)
            for future in done:
                row = pending.pop(future)
                result = future.result()
                gone = gone_in_a_row(gone, result)
                halted = gone >= CHROME_GONE_ROWS or (stop_at and time.monotonic() >= stop_at)
                next_row = None if halted else next(remaining, None)
                if next_row is not None:
                    pending[executor.submit(read, next_row)] = next_row
                yield row, result


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--bucket", action="append", default=[],
                    help="only rows in this bucket, repeatable")
    ap.add_argument("--all", action="store_true", help="every row still open")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--budget", type=int, metavar="SECONDS",
                    help="start no new row after this time; the rest come first in the next run")
    args = ap.parse_args()
    if not args.bucket and not args.all:
        sys.exit("Name a --bucket, or pass --all.")

    today = str(datetime.date.today())
    rows = [r for r in report.load(include_verification=False) if not r.get("closed")]
    if not args.all:
        rows = [r for r in rows if r["bucket"] in set(args.bucket)]
    print(f"{len(rows)} rows to check", file=sys.stderr)

    counts = {"live": 0, "closed": 0, "unknown": 0}
    failed = False
    relinked = 0
    no_link = 0
    timed_out = 0
    saved = json.loads(RESULTS.read_text()) if RESULTS.exists() else {}
    rows = oldest_first(rows, saved)
    stop_at = time.monotonic() + args.budget if args.budget else None
    done = 0
    gone = 0
    for number, (row, result) in enumerate(check_rows(rows, stop_at), 1):
        done = number
        status, link, evidence, reason, expired = result[:5]
        gone = gone_in_a_row(gone, result)
        url = row["url"]
        counts[status] += 1
        timed_out += expired
        entry = {"status": status, "link": link, "date": today}
        label = f"{row['company']}: {row['title'][:50]}"
        if reason:
            entry["reason"] = reason
            print(f"  unknown  {label}: {reason}", file=sys.stderr, flush=True)
        if status == "closed":
            entry["closure_evidence"] = evidence or {"page_read_closed": True}
            print(f"  closed   {label}\n           {url}")
        elif status == "live":
            if link and link != url:
                relinked += 1
                print(f"  relink   {label}\n           {url}\n           -> {link}")
            elif not link:
                no_link += 1
                print(f"  no link  {label}\n           {url}")
        previous = saved.get(url, {})
        if status == "unknown" and previous.get("status") in ("live", "closed"):
            entry = {**{k: v for k, v in previous.items() if k != "reason"}, "tried": today,
                     **({"reason": reason} if reason else {})}
        # A row that Chrome could not open keeps its place at the front of the next run.
        if not chrome_gone(reason):
            saved[url] = entry
        if number % 25 == 0:
            if not args.dry_run:
                storage.write_json(RESULTS, saved, indent=1)
            print(f"  {number}/{len(rows)} checked ({timed_out} timed out)", file=sys.stderr, flush=True)

    if args.dry_run:
        print("\ndry run, nothing written")
    else:
        storage.write_json(RESULTS, saved, indent=1)
        mostly_unread = counts["unknown"] >= UNKNOWN_FAILS and counts["unknown"] * 2 > done
        no_chrome = gone >= CHROME_GONE_ROWS
        why = {"why": f"Chrome stopped reading pages. {len(rows) - done} rows wait for the next run" if no_chrome
               else f"{counts['unknown']} of {done} rows could not be checked ({timed_out} timed out)"}
        failed = mostly_unread or no_chrome
        runlog.record("verification", ok=not failed, checked=done, left=len(rows) - done,
                      relinked=relinked, no_link=no_link, timed_out=timed_out, **counts,
                      **(why if mostly_unread or no_chrome else {}))
    print(json.dumps(counts))
    print(f"\n  {counts['closed']} closed, {relinked} link fixes, {no_link} with no link, "
          f"{counts['unknown']} still unknown ({timed_out} timed out), "
          f"{done - counts['closed'] - relinked - no_link - counts['unknown']} unchanged, "
          f"{len(rows) - done} left for the next run")
    return int(failed)


if __name__ == "__main__":
    if sys.argv[1:] == ["--link-worker"]:
        serve_links(checked)
        sys.exit(0)
    with (HERE / ".verification.lock").open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit("Posting verification is already running.")
        sys.exit(main())
