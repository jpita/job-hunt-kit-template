"""Read LinkedIn jobs and hiring posts in the connected local Chrome profile."""

import datetime as dt
import json
import re
from urllib.parse import urlsplit

import chrome_bridge
import config
import runlog
import storage

CACHE = config.STATE / 'work' / 'linkedin' / 'results.json'
ENABLED = bool(getattr(config.S, 'LINKEDIN_SCAN', False))
FEED = bool(getattr(config.S, 'LINKEDIN_FEED', False))
SEARCHES = list(getattr(config.S, 'LINKEDIN_SEARCHES', []))
FEED_MATCH = getattr(config.S, 'LINKEDIN_FEED_MATCH', '') or (
    f'active {config.ROLE_NOUN} vacancies, any seniority or pay, explicitly fully remote '
    f'and open to {config.HOME_LABEL} or worldwide')
LANGUAGE = getattr(config.S, 'LINKEDIN_LANGUAGE', 'English')
ENGLISH = {'unknown': 'Not stated', 'partial_feed': 'Feed only partly read',
           'failed': 'Read failed', 'bad_link': 'Partly read, invalid link'}
# The words that the report shows. The run record is in English, as every other record is.
TEXT = ({'unknown': 'Não informada', 'partial_feed': 'Leitura parcial do feed',
         'failed': 'Falha na leitura', 'bad_link': 'Leitura parcial, link inválido'}
        if LANGUAGE == 'Portuguese' else ENGLISH)
SOURCES = ('linkedin_jobs', 'linkedin_feed') if FEED else ('linkedin_jobs',)

def load():
    return json.loads(CACHE.read_text()) if CACHE.exists() else {}


def read_listing(url):
    page = chrome_bridge.read(url)
    if page.get('linkedin_login'):
        raise ValueError('LinkedIn login required in the connected Chrome profile')
    if page.get('blocked') or page.get('error'):
        raise ValueError(page.get('error') or 'LinkedIn blocked the connected Chrome profile')
    return page.get('linkedin_items', [])


def read_jobs():
    jobs, errors = {}, []
    with chrome_bridge.connected():
        for search in SEARCHES:
            try:
                jobs.update((job['url'], job) for job in read_listing(search))
            except (ValueError, chrome_bridge.Unavailable) as error:
                errors.append(str(error))
    status = '; '.join(dict.fromkeys(errors)) or ('ok' if jobs else 'LinkedIn Chrome search returned no jobs')
    return {'status': status, 'items': list(jobs.values())}


def read_feed():
    with chrome_bridge.connected():
        items = read_listing('https://www.linkedin.com/feed/')
    return {'status': 'ok' if items else 'Connected Chrome loaded the feed but no posts were parsed',
            'items': items}


def scan():
    with chrome_bridge.connected():
        jobs = read_jobs()
        try:
            feed_result = read_feed() if FEED else {'status': 'off', 'items': []}
        except (ValueError, chrome_bridge.Unavailable) as error:
            feed_result = {'status': str(error)[:150], 'items': []}
    counts = {'screenshot': 0}
    data = {'linkedin_jobs': jobs, 'linkedin_feed': feed_result, 'counts': counts}
    feed = []
    role = re.compile(config.ROLE_GATE.pattern, re.I) if config.ROLE_GATE.pattern else None
    hidden = [re.escape(name) for name in (getattr(config.S, 'HIDE_AGGREGATORS', ()) or ()) if name]
    skip = re.compile('|'.join([*hidden, r'hybrid', r'híbrido', r'on-site', r'on site', r'presencial', r'\bcourses?\b', r'\bcursos?\b']), re.I)
    remote = re.compile(r'\b(?:remote|remoto|remota|worldwide|anywhere)\b', re.I)
    for item in data['linkedin_feed']['items']:
        text = item.pop('text', item.get('evidence') or '')
        if skip.search(text) or not remote.search(text):
            continue
        if role and not role.search(text) and FEED_MATCH and not re.search(re.escape(FEED_MATCH[:40]), text, re.I):
            if not role.search(item.get('title') or ''):
                continue
        feed.append(item)
    data['linkedin_feed']['items'] = feed
    data['linkedin_jobs']['items'] = [
        {**item, 'company': TEXT['unknown'] if item.get('company') == 'UNKNOWN_COMPANY' else item.get('company')}
        for item in data['linkedin_jobs']['items']]
    counts = data['counts']
    print('Feed actions', counts, flush=True)
    return data, counts


def permalink(source, url):
    p = urlsplit(url)
    if p.scheme != 'https' or p.hostname not in ('linkedin.com', 'www.linkedin.com', 'br.linkedin.com'):
        return None
    if source == 'linkedin_jobs':
        match = re.fullmatch(r'/jobs/view/(?:[^/]*-)?(\d+)/?', p.path)
        if match:
            return 'https://www.linkedin.com/jobs/view/' + match[1] + '/'
    elif re.fullmatch(r'/(?:posts/[\w-]+|feed/update/urn:li:(?:activity|share|ugcPost):\d+)/?', p.path):
        return 'https://www.linkedin.com' + p.path.rstrip('/') + '/'


def in_english(status):
    for key in ('partial_feed', 'failed', 'bad_link'):
        status = status.replace(TEXT[key], ENGLISH[key])
    return ' '.join(status.split())


def main():
    if not ENABLED:
        print('LinkedIn scan is off. Set LINKEDIN_SCAN = True in me/search.py to turn it on.')
        return 0
    if not SEARCHES:
        print('LINKEDIN_SEARCHES in me/search.py is empty')
        return 1
    today = dt.date.today()
    previous = load()
    rows = {u:r for u,r in previous.get('rows', {}).items()
            if r.get('bucket') in SOURCES and (today - dt.date.fromisoformat(r['last_seen'])).days < 7}
    try:
        data, counts = scan()
    except (OSError, chrome_bridge.Unavailable, ValueError, KeyError, TypeError) as exc:
        counts = {}
        data = {s:dict(status=TEXT['failed'] + ' (' + type(exc).__name__ + ')', items=[]) for s in SOURCES}
    status = {}
    found = set()
    for source in SOURCES:
        status[source] = data[source]['status'][:150]
        for item in data[source]['items']:
            url = permalink(source, item.get('url', ''))
            if not url:
                status[source] = TEXT['bad_link']
                continue
            title, company, evidence = (str(item.get(k) or '').strip() for k in ('title','company','evidence'))
            hidden = [re.escape(name) for name in (getattr(config.S, 'HIDE_AGGREGATORS', ()) or ()) if name]
            skip = re.compile('|'.join([*hidden, r'banco de talentos', r'talent pool', r'\b(?:hybrid|híbrido|híbrida|presencial|on-site)\b']), re.I)
            if not title or not evidence or skip.search(' '.join((title,company,evidence))):
                continue
            posted = item.get('posted') or ''
            rows[url] = dict(url=url, company=company or TEXT['unknown'], title=title,
                bucket=source, loc=f'Remote · {config.HOME_LABEL}', home=True, hard=[], soft=[evidence],
                posted=posted if re.fullmatch(r'\d{4}-\d{2}-\d{2}',posted) else '',
                first_seen=rows.get(url,{}).get('first_seen',str(today)), last_seen=str(today),
                pay='', closed='', alt_url='')
            if source == 'linkedin_jobs':
                found.add(url)
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    storage.write_json(CACHE, dict(date=str(today), status=status, rows=rows, counts=counts))
    problems = [f'{source}: {in_english(value)}' for source, value in status.items() if value != 'ok']
    earlier = max((run.get('found', 0) for run in runlog.load() if run.get('kind') == 'linkedin'
                   and runlog.age_days(run.get('when'), today) in range(8)), default=0)
    if earlier >= 10 and len(found) * 2 < earlier:
        problems.append(f'found {len(found)}, earlier runs found {earlier}')
    ok = not problems
    totals = {s:sum(r['bucket']==s and r['last_seen']==str(today) for r in rows.values()) for s in SOURCES}
    why = '' if ok else 'LinkedIn incomplete. ' + '; '.join(problems)
    runlog.record('linkedin', ok=ok, **totals, **counts, found=len(found), why=why)
    print(status, totals, counts)
    return int(not ok)


if __name__ == '__main__':
    raise SystemExit(main())
