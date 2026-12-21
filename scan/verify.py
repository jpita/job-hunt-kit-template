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
import argparse, datetime, fcntl, json, re, sys
import concurrent.futures as cf
import urllib.request
from urllib.parse import urlsplit

import google_scan as g
import chrome_bridge
import config
import report
import runlog
from posting_url import posting_url
import storage

HERE = config.STATE
RESULTS = HERE / "link-checks.json"

GH_JID = re.compile(r"[?&]gh_jid=(\d+)")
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


def link_works(url, jid):
    """True when the URL serves that posting's own page, redirects included."""
    status, final, page = g.fetch_page(url)
    if status != 200:
        return False
    # Landing on a board root, with or without an error flag, is not the
    # posting. Greenhouse marks it; Ashby serves its normal shell and says so
    # only in the page data.
    if "error=true" in final or re.search(r'"posting"\s*:\s*null', page):
        return False
    return jid in final


def working_link(src, slug, jid, current):
    """The first link that actually opens the posting, or "" when none does."""
    if link_works(current, jid):
        return current
    if src == "greenhouse":
        tries = [f"https://job-boards.greenhouse.io/{slug}/jobs/{jid}",
                 f"https://job-boards.greenhouse.io/embed/job_app?for={slug}&token={jid}"]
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
            data = g.get(endpoint)
            jobs = data.get('jobs') if isinstance(data, dict) else None
            if (not isinstance(jobs, list) or data.get('meta', {}).get('total', len(jobs)) != len(jobs)
                    or any(str(job['id']) == str(jid) for job in jobs)):
                return None
            status, _, _ = g.fetch_page(endpoint + '/' + jid)
            if status in (404, 410):
                return dict(current_board_url=endpoint, current_board_read=True,
                            target_absent=True, posting_removed=True, posting_status=status)
        elif (parts.hostname or '').endswith('.myworkdayjobs.com'):
            if chrome_bridge.enabled():
                return None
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
            if not explicit and g.fetch_page(endpoint + '/job/' + slug)[0] not in (404, 410):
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
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        pass
    return None


def check(row):
    """("live"|"closed"|"unknown", working link) for one row.

    The board API and the public page are asked separately, and the link is
    resolved once: a posting can be live with a dead link, and a link that
    opens can outlive the API entry, so neither answer alone decides.
    """
    row = {**row, "url": posting_url(row["url"])}
    b = board_of(row)
    if not b:
        state, _ = g.read_page(row["url"], row.get("company", ""))
        if state != "live" and closure_evidence(row):
            return "closed", ""
        return ("live", row["url"]) if state == "live" else ("unknown", "")
    src, slug, jid = b
    if chrome_bridge.enabled():
        original = row['url']
        states = []
        for url in dict.fromkeys((original, row.get('alt_url') or original)):
            state, _ = g.read_page(url, slug)
            if state == 'live':
                return 'live', url
            page = chrome_bridge.read(posting_url(url))
            title = ' '.join((row.get('title') or '').casefold().split())
            lines = {' '.join(line.casefold().split()) for line in page.get('body', '').splitlines()}
            if (state == 'unknown' and title and title in lines
                    and jid.casefold() in page.get('resolved_url', '').casefold()
                    and chrome_bridge.status(page) in (0, 200)):
                return 'live', url
            states.append(state)
        if all(state == 'closed' for state in states):
            return 'closed', ''
        return 'unknown', ''
    if src not in g.FETCH:
        job = g.fetch_public(slug, jid, row['url'])
        if job and job.get('title') and job.get('body'):
            return 'live', ''
        state, _ = g.read_page(row['url'], slug)
        if state != 'live' and closure_evidence(row):
            return 'closed', ''
        return state, ''
    try:
        on_api = bool(g.FETCH[src](slug, jid, row["url"]))
        link = working_link(src, slug, jid, row["url"])
    except Exception:
        return "unknown", ""
    if on_api or link:
        return "live", link
    state, _ = g.read_page(row["url"], slug)
    if state != 'closed' and closure_evidence(row):
        return 'closed', ''
    return ("closed" if state == "closed" else "unknown"), ""


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--bucket", action="append", default=[],
                    help="only rows in this bucket, repeatable")
    ap.add_argument("--all", action="store_true", help="every row still open")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    if not args.bucket and not args.all:
        sys.exit("Name a --bucket, or pass --all.")

    today = str(datetime.date.today())
    rows = [r for r in report.load(include_verification=False) if not r.get("closed")]
    if not args.all:
        rows = [r for r in rows if r["bucket"] in set(args.bucket)]
    print(f"{len(rows)} rows to check", file=sys.stderr)

    with cf.ThreadPoolExecutor(8) as ex:
        results = list(zip(rows, ex.map(check, rows)))

    counts = {"live": 0, "closed": 0, "unknown": 0}
    relinked = 0
    updates = {}
    for row, (status, link) in results:
        url = row["url"]
        counts[status] += 1
        entry = {"status": status, "link": link, "date": today}
        label = f"{row['company']}: {row['title'][:50]}"
        if status == "closed":
            evidence = closure_evidence(row)
            if chrome_bridge.enabled() and not evidence:
                evidence = {"posting_removed": True, "verified_navigation": True}
            if evidence:
                entry["closure_evidence"] = evidence
            print(f"  closed   {label}\n           {url}")
        elif status == "live":
            if link and link != url:
                relinked += 1
                print(f"  relink   {label}\n           {url}\n           -> {link}")
            elif not link:
                relinked += 1
                print(f"  no link  {label}\n           {url}")
        updates[url] = entry

    if args.dry_run:
        print("\ndry run, nothing written")
    else:
        saved = json.loads(RESULTS.read_text()) if RESULTS.exists() else {}
        saved.update(updates)
        storage.write_json(RESULTS, saved, indent=1)
        runlog.record("verification", ok=True, checked=len(rows), relinked=relinked, **counts)
    print(json.dumps(counts))
    print(f"\n  {counts['closed']} closed, {relinked} link fixes, {counts['unknown']} still unknown, "
          f"{len(rows) - counts['closed'] - relinked - counts['unknown']} unchanged")


if __name__ == "__main__":
    with (HERE / ".verification.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        main()
