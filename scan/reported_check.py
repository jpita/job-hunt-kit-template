#!/usr/bin/env python3
"""Recheck open wrong-bucket reports, without changing classification rules.

Off until REPORTED_CHECK = True in me/search.py. Run daily before report.py.
--dry-run fetches evidence without saving it.
Closure needs observations on two different dates in your time zone. Only recognised
complaints supported by fresh evidence are resolved; everything else stays open.
"""
import argparse
import collections
import concurrent.futures as cf
import datetime
import fcntl
import json
import pathlib
import re
import sys
from zoneinfo import ZoneInfo

import bodies
import google_scan as g
import chrome_bridge
import config
import judge
import report
import rule_reports
import runlog
import rules
import storage
import verify

HERE = config.STATE
ENABLED = bool(getattr(config.S, "REPORTED_CHECK", False))
# This many jobs whose read raised an error, and more than half of all, fail the step.
UNREAD_FAILS = 3
ROLE_NOTES = getattr(config.S, "REPORTED_ROLE_NOTES", "") or (
    r"not (?:a )?" + re.escape(config.ROLE_NOUN) + r"(?: (?:role|position|postion))?|not tech")
COUNTRIES = {"canada": "canada", "india": "india", "us": "united states",
             "philippines": "philippines", "philipines": "philippines"}


def complaints(item):
    """Strict vocabulary: unknown text prevents automatic resolution."""
    note = (item.get("note") or "").strip().lower().rstrip(".! ")
    issues = []
    for part in re.split(r"\s*(?:[,;]|\band\b)\s*", note) if note else []:
        if re.fullmatch(ROLE_NOTES, part):
            issues.append(("role", ""))
        elif part in ("not remote", "no remote", "hybrid", "on-site", "on site"):
            issues.append(("onsite", ""))
        elif part in ("wrong location", "wrong localtion", "wrong country"):
            issues.append(("country", ""))
        elif part in ("closed", "404"):
            issues.append(("closed", ""))
        else:
            place = re.sub(r"^location\s+|\s+only$", "", part)
            issues.append(("country", COUNTRIES[place]) if place in COUNTRIES
                          else ("manual", part))
    return issues


def read(row):
    """Fresh posting evidence; access errors and generic redirects are unknown."""
    board = verify.board_of(row)
    if board:
        src, slug, jid = board
        fetcher = g.FETCH.get(src, g.fetch_public)
        job = fetcher(slug, jid, row["url"])
        if job and job.get("title") and job.get("body"):
            return "live", job
    else:
        slug = row.get("company", "")
    # Read the alternate application link too: a rotten original must not
    # close a posting with a working replacement.
    states = []
    for url in dict.fromkeys([row["url"], row.get("alt_url") or row["url"]]):
        status, final, page = g.fetch_page(url)
        if status == 200 or (status == 0 and page):
            job = g.from_jsonld(page, url, slug)
            if job and job.get("title") and job.get("body"):
                return "live", job
        gone = bool(board and board[0] in g.FETCH) and (status in (404, 410) or (status in (0, 200) and (
            bool(re.search(r'"posting"\s*:\s*null', page)) or
            ("greenhouse" in url and "error=true" in final))))
        if not gone and status == 200 and page:
            gone = g.desktop_removed(url, final)
        states.append("closed" if gone else "unknown")
    return ("closed" if all(s == "closed" for s in states) else "unknown"), None


def evaluate(item, state, job, today):
    """A report is resolved independently of other reports for the same job."""
    issues = complaints(item)
    check = dict(date=today, state=state, issues=sorted({x[0] for x in issues}))
    if state == "closed":
        previous = item.get("last_check") or {}
        first = previous.get("closure_first_seen") if previous.get("state") == "closed" else None
        check["closure_first_seen"] = first or today
        confirmed = bool(first and first < today)
        check["note"] = ("Posting gone on two separate days; archived." if confirmed
                         else "Posting appears gone; waiting for another day's confirmation.")
        return check, "closed" if confirmed else ""
    if state != "live":
        check["note"] = "Could not verify the posting; report stays open."
        return check, ""
    bucket, hard, soft = judge.judge(job)
    check.update(bucket=bucket, evidence=hard + soft)
    geo = [h for h in hard if h.startswith(judge.GEO_PREFIX)]
    def supported(issue):
        kind, place = issue
        if kind == "role":
            return rules.canonical_bucket(bucket) == "notqa" and any(r in soft for r in (
                rules.NOT_QA_REASON, rules.WRONG_ROLE_REASON, rules.PHYSICAL_QUALITY_REASON))
        if kind == "onsite":
            return "mentions hybrid or on-site" in soft
        if kind == "country":
            aliases = ("united states", "us-", "us only", " us", " to us") if place == "united states" else (place,)
            return bool(geo) and (not place or any(a in h.lower() for a in aliases for h in geo))
        return False
    expected = item.get("expected") or ""
    matched = bool(issues or expected) and all(supported(i) for i in issues)
    if expected:
        matched = matched and expected == bucket
    check["note"] = (f"Fresh evidence matches your correction; classified as {bucket}." if matched
                     else f"Current classification: {bucket}; your correction still needs review.")
    return check, bucket if matched else ""


def key(item):
    return json.dumps({k: item.get(k) for k in (
        "url", "date", "note", "expected", "reasons", "bucket_now")}, sort_keys=True)


def apply_results(results, today):
    """Persist fresh verdicts before removing the Reported override."""
    board = json.loads(report.BOARD.read_text()) if report.BOARD.exists() else {}
    google = json.loads(report.GOOGLE.read_text()) if report.GOOGLE.exists() else []
    cache = bodies.load()
    by_identity = collections.defaultdict(list)
    for url, row in board.items():
        by_identity[report.job_identity(url)].append((url, row, True))
    for row in google:
        by_identity[report.job_identity(row["url"])].append((row["url"], row, False))
    updates = {}
    for item, state, job, check, resolved in results:
        updates[key(item)] = (check, resolved)
        for url, row, is_board in by_identity[report.job_identity(item["url"])]:
            if state == "live":
                bucket, hard, soft = judge.judge(job)
                row.pop("closed", None)
                if is_board:
                    row["blocked"], row["check"] = hard, soft
                else:
                    row["bucket"], row["hard"], row["soft"] = bucket, hard, soft
                row["title"], row["loc"] = job["title"], job.get("loc") or ""
                row["home"] = bool(rules.HOME_FLAG.search(
                    f'{job.get("loc", "")} {job.get("body", "")}'))
                bodies.put(cache, url, job)
            elif resolved == "closed":
                row["closed"] = today
                if not is_board:
                    row["bucket"] = "closed"
                    row["soft"] = ["posting gone on two separate days"]
    storage.write_json(report.BOARD, board, indent=1)
    storage.write_json(report.GOOGLE, google, indent=1)
    bodies.save(cache)
    # Reload under the same lock as browser submissions: keep newly added
    # reports and never apply old evidence to a newly submitted correction.
    with rule_reports.locked():
        items = rule_reports.load()
        for item in items:
            if not item.get("open") or key(item) not in updates:
                continue
            check, resolved = updates[key(item)]
            item["last_check"] = check
            if resolved:
                item.update(open=False, resolved=today, resolution=dict(
                    bucket=resolved, note=check["note"], evidence=check.get("evidence", [])))
        rule_reports.save(items)


def run(dry_run=False):
    today = datetime.datetime.now(ZoneInfo(config.TIMEZONE) if config.TIMEZONE else None).date().isoformat()
    items = [i for i in rule_reports.load() if i.get("open")]
    rows = {report.job_identity(r["url"]): r for r in report.load()}
    targets = {}
    for item in items:
        identity = report.job_identity(item["url"])
        if identity not in targets:
            row = dict(rows.get(identity) or item)
            row["url"] = item["url"]
            targets[identity] = row
    errors = []

    def safe_read(row):
        try:
            return read(row)
        except Exception as error:
            errors.append(error)
            return "unknown", None
    # Small, bounded fan-out against direct ATS endpoints, never Google search.
    with cf.ThreadPoolExecutor(max_workers=4) as pool:
        evidence = dict(zip(targets, pool.map(safe_read, targets.values())))
    results = []
    for item in items:
        identity = report.job_identity(item["url"])
        state, job = evidence[identity]
        check, resolved = evaluate(item, state, job, today)
        results.append((item, state, job, check, resolved))
    if not dry_run and results:
        apply_results(results, today)
    counts = collections.Counter(resolved or "pending" for *_, resolved in results)
    print(f'{len(items)} reports / {len(evidence)} jobs checked; '
          f'{sum(v for k, v in counts.items() if k != "pending")} resolved; '
          f'{counts["pending"]} pending' + (" (dry run)" if dry_run else ""))
    groups = collections.Counter(
        ", ".join(check["issues"]) or "unspecified correction"
        for *_, check, resolved in results if not resolved)
    for label, count in groups.most_common():
        print(f"  {count} pending: {label}")
    # A page that was read and proves nothing is not a failed read.
    unread = len(errors)
    failed = unread >= UNREAD_FAILS and unread * 2 > len(evidence)
    if not dry_run:
        runlog.record("reported", ok=not failed, checked=len(items), jobs=len(evidence), unread=unread,
                      resolved=len(items) - counts["pending"], pending=counts["pending"],
                      **({"why": f"{unread} of {len(evidence)} reported jobs could not be read"} if failed else {}))
    return results, failed


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    if not ENABLED:
        print("reported check is off; set REPORTED_CHECK = True in me/search.py")
        return 0
    with (HERE / ".reported-check.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return int(run(args.dry_run)[1])


if __name__ == "__main__":
    sys.exit(main())
