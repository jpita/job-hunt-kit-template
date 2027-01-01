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
COPIES = config.STATE / 'work' / 'old-links'
UNFINISHED = COPIES / 'unfinished.json.gz'


def names(url):
    return {('job', report.job_identity(url)), ('link', report.link_identity(url))}


def yours(mark):
    return bool(mark.get('state') in ('applied', 'wont') or mark.get('verdict') or mark.get('application'))


def read(path, empty):
    """A file that cannot be read stops the cleanup. Read as empty, it would hide what has to stay."""
    if not path.exists():
        return empty
    data = json.loads(gzip.decompress(path.read_bytes()) if path.suffix == '.gz' else path.read_text())
    if type(data) is not type(empty):
        raise ValueError(f'{path.name} is not as expected')
    return data


def check():
    """Every list that protects a link must be readable."""
    for path, empty in ((marks.F, {}), (rule_reports.F, []), (scan_agent_state.F, {}),
                        *((path, {}) for path in (report.HERE / 'sources').glob('*.json'))):
        read(path, empty)
    if not all(isinstance(mark, (str, dict)) for mark in read(marks.F, {}).values()):
        raise ValueError(f'{marks.F.name} is not as expected')
    if report.LINKEDIN:
        import linkedin_scan
        read(linkedin_scan.CACHE, {})


def choose(found, board, google, today):
    """(every link to remove now, how many more wait for a later run)."""
    cutoff = str(today - datetime.timedelta(days=DAYS))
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
        if (row or other) and not row.get('closed') and not other.get('closed'):
            returning.append((saved[url], url))
        else:
            gone.add(url)
    returning = [url for _, url in sorted(returning)]
    later = set().union(*map(names, returning[RETURNING:]))
    now = {url for url in gone | set(returning[:RETURNING]) if not names(url) & later}
    return now, len(set(returning) - now)


def records(old, dropped):
    """The saved records of these links, and what is left of each file without them."""
    board, google = read(report.BOARD, {}), read(report.GOOGLE, [])
    reviews, texts = read(review_decisions.F, {}), read(bodies.F, {})
    taken = dict(board={url: row for url, row in board.items() if url in old},
                 google=[row for row in google if row['url'] in old],
                 reviews={key: item for key, item in reviews.items() if key in dropped},
                 texts={url: text for url, text in texts.items() if url in old})
    left = dict(board={url: row for url, row in board.items() if url not in old},
                google=[row for row in google if row['url'] not in old],
                reviews={key: item for key, item in reviews.items() if key not in dropped},
                texts={url: text for url, text in texts.items() if url not in old})
    return taken, left


def write(data):
    storage.write_json(review_decisions.F, data['reviews'], indent=1)
    bodies.save(data['texts'])
    # The rows go last: a run that stops before this finds the same links again.
    storage.write_json(report.GOOGLE, data['google'], indent=1)
    storage.write_json(report.BOARD, data['board'], indent=1)


def put_back(taken, urls):
    """Give these links their records again. A record that was saved since then stays."""
    _, now = records(set(), set())
    keys = {review_decisions.identity(url) for url in urls}
    present = {row['url'] for row in now['google']}
    write(dict(board={**{url: row for url, row in taken['board'].items() if url in urls}, **now['board']},
               google=now['google'] + [row for row in taken['google'] if row['url'] in urls - present],
               reviews={**{key: item for key, item in taken['reviews'].items() if key in keys}, **now['reviews']},
               texts={**{url: text for url, text in taken['texts'].items() if url in urls}, **now['texts']}))


def finish(name):
    UNFINISHED.replace(COPIES / name)
    return COPIES / name


def recover(today):
    """A run that stopped halfway gives every record back. This run then chooses again, with your newest marks."""
    if not UNFINISHED.exists():
        return
    taken = read(UNFINISHED, {})
    put_back(taken, {*taken['board'], *(row['url'] for row in taken['google']), *taken['texts'], *taken['marks']})
    finish(f'{today}-{int(time.time())}-stopped.json.gz')
    print('an earlier cleanup stopped halfway, its records are back')


def remove(today, apply=False):
    check()
    if apply:
        recover(today)
    found, reported = marks.read(), rule_reports.load()
    board, google = read(report.BOARD, {}), read(report.GOOGLE, [])
    old, later = choose(found, board, google, today)
    print(f'{len(old)} links saved over {DAYS} days ago' + (f', {later} more in the next runs' if later else ''))
    if not apply or not old:
        return old
    stay = {review_decisions.identity(url) for url in {*found, *board, *(row['url'] for row in google)} - old}
    dropped = {review_decisions.identity(url) for url in old} - stay
    taken, left = records(old, dropped)
    COPIES.mkdir(parents=True, exist_ok=True)
    storage.write_bytes(UNFINISHED, gzip.compress(json.dumps(
        dict(taken, marks={url: found[url] for url in old & set(found)})).encode()))
    write(left)
    # The page shows the saved rows with the live marks. Without this build, a removed mark would show its job again.
    failed = None
    try:
        report.main()
    except Exception as error:
        failed = error
    with marks.locked(), rule_reports.locked():
        check()
        now = marks.read()
        # You can click on a job while this runs. That job gets its records back.
        touched = {url for url in {*now, *found} if now.get(url) != found.get(url)}
        touched |= {item['url'] for item in rule_reports.load() if item not in reported}
        keep = set().union(*map(names, touched))
        back = {url for url in old if names(url) & keep}
        if back:
            put_back(taken, back)
        if failed:
            raise failed
        copy = finish(f'{today}-{int(time.time())}.json.gz')
        marks.save({url: mark for url, mark in now.items() if url not in old - back})
    if back:
        report.main()
    print(f'copy of the removed records: {copy}')
    return old - back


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
