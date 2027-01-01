#!/usr/bin/env python3
"""Remove saved links some days after they were saved. Off unless KEEP_LINKS_DAYS is set in me/search.py.

Links with a decision or a rating of yours stay, and so do links that you reported. A link goes with its saved
review and page text. A job that is still advertised comes back as new, and is reviewed again.

  python3 old_links.py            count only
  python3 old_links.py --apply    remove, after a copy of the removed records in work/old-links/
"""
import argparse
import datetime
import fcntl
import gzip
import json
import time
from zoneinfo import ZoneInfo

import bodies
import config
import marks
import report
import review_decisions
import rule_reports
import scan_agent_state
import storage

DAYS = int(getattr(config.S, 'KEEP_LINKS_DAYS', 0) or 0)
# Jobs that can come back need a new review. More than this in one run would not fit in the review step.
RETURNING = 100
# Every board is read once in seven days, so a link not seen for longer is no longer advertised there.
SEEN_DAYS = 8
COPIES = config.STATE / 'work' / 'old-links'


def names(url):
    return {('job', report.job_identity(url)), ('link', report.link_identity(url))}


def yours(mark):
    return bool(mark.get('state') in ('applied', 'wont') or mark.get('verdict') or mark.get('application'))


def read(path, empty):
    return json.loads(path.read_text()) if path.exists() else empty


def choose(found, board, google, today):
    """(every link to remove now, how many more wait for a later run)."""
    cutoff = str(today - datetime.timedelta(days=DAYS))
    seen_lately = str(today - datetime.timedelta(days=SEEN_DAYS))
    google_rows = {row['url']: row for row in google}
    stay = {url for url, mark in found.items() if yours(mark)}
    stay |= {item['url'] for item in [*rule_reports.load(), *scan_agent_state.load().values()] if item.get('url')}
    # These lists are written again on every scan, so their links would come back without the mark.
    stay |= {url for listings in report.private_sources().values() for url in listings}
    if report.LINKEDIN:
        import linkedin_scan
        stay |= set(linkedin_scan.load().get('rows', {}))
    saved = {url: (found.get(url) or {}).get('date') or max((board.get(url) or {}).get('date') or '',
                                                            (google_rows.get(url) or {}).get('first_seen') or '')
             for url in {*found, *board, *google_rows}}
    stay |= {url for url, day in saved.items() if not day or day >= cutoff}
    # A mark counts for every spelling of its link, so the links of one job go together.
    keep = set().union(*map(names, stay))
    gone, returning = set(), []
    for url in set(saved) - stay:
        if names(url) & keep:
            continue
        row, other = board.get(url) or {}, google_rows.get(url) or {}
        open_on_board = row and not row.get('closed') and row.get('last_seen', '') >= seen_lately
        if open_on_board or other and not other.get('closed') and not row.get('closed'):
            returning.append((saved[url], url))
        else:
            gone.add(url)
    returning = [url for _, url in sorted(returning)]
    later = set().union(*map(names, returning[RETURNING:]))
    now = {url for url in gone | set(returning[:RETURNING]) if not names(url) & later}
    return now, len(set(returning) - now)


def remove(today, apply=False):
    found = marks.read()
    board, google = read(report.BOARD, {}), read(report.GOOGLE, [])
    old, later = choose(found, board, google, today)
    print(f'{len(old)} links saved over {DAYS} days ago' + (f', {later} more in the next runs' if later else ''))
    if not apply or not old:
        return old
    reviews, texts = review_decisions.load(), bodies.load()
    stay = {review_decisions.identity(url) for url in {*found, *board, *(row['url'] for row in google)} - old}
    dropped = {review_decisions.identity(url) for url in old} - stay
    removed = dict(marks={url: found[url] for url in old & set(found)},
                   board={url: board[url] for url in old & set(board)},
                   google=[row for row in google if row['url'] in old],
                   reviews={key: reviews[key] for key in dropped & set(reviews)},
                   texts={url: texts[url] for url in old & set(texts)})
    COPIES.mkdir(parents=True, exist_ok=True)
    copy = COPIES / f'{today}-{int(time.time())}.json.gz'
    storage.write_bytes(copy, gzip.compress(json.dumps(removed).encode()))
    storage.write_json(report.BOARD, {url: row for url, row in board.items() if url not in old}, indent=1)
    storage.write_json(report.GOOGLE, [row for row in google if row['url'] not in old], indent=1)
    storage.write_json(review_decisions.F, {key: item for key, item in reviews.items() if key not in dropped}, indent=1)
    bodies.save({url: text for url, text in texts.items() if url not in old})
    # The page shows the saved rows with the live marks. Without this build, a removed mark would show its job again.
    report.main()
    with marks.locked():
        now = marks.read()
        marks.save({url: mark for url, mark in now.items() if url not in old or mark != found.get(url)})
    print(f'copy of the removed records: {copy}')
    return old


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    if not DAYS:
        print('KEEP_LINKS_DAYS is not set in me/search.py. Nothing to do.')
        raise SystemExit
    with (config.STATE / '.agent-check.lock').open('a+') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        remove(datetime.datetime.now(ZoneInfo(config.TIMEZONE or 'UTC')).date(), args.apply)
