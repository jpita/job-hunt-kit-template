#!/usr/bin/env python3
"""Collect posting URLs from Google and any listing pages you add, through the Chrome bridge.

Each query in GOOGLE_QUERIES (me/search.py) runs once per host below.
One result page per query, never pagination: repeated pagination got the
Chrome session blocked. The bridge paces every page
load. Each Google page is saved as a numbered checkpoint, so a rerun on the same
day resumes at the first missing page. The dated harvest file is written only
when every Google page is saved.

Exit 0: harvest saved. Exit 3: Google blocked. Exit 1: incomplete.
"""
from datetime import datetime
from html import unescape
from html.parser import HTMLParser
import json
import re
import sys
import time
from urllib.parse import parse_qs, quote, urljoin, urlsplit
from zoneinfo import ZoneInfo

import chrome_bridge
import config
from posting_url import posting_url
import runlog
import storage

CHECKPOINTS = config.STATE / 'google-harvest'
ZONE = ZoneInfo(config.TIMEZONE or 'UTC')

HOSTS = ['jobs.lever.co', 'boards.greenhouse.io', 'job-boards.greenhouse.io', 'jobs.ashbyhq.com']
EXTRA_HOSTS = ['apply.workable.com', 'jobs.smartrecruiters.com', 'myworkdayjobs.com', 'teamtailor.com',
               'recruitee.com', 'breezy.hr', 'ats.rippling.com']
SALARY_HOSTS = ['jobs.ashbyhq.com', 'greenhouse.io', 'jobs.lever.co', *EXTRA_HOSTS]
SEARCH_ROLES = getattr(config.S, 'GOOGLE_ROLES', '')
SALARY_TERMS = '("salary range" OR "pay range" OR "compensation range")'
SALARY_EXCLUSIONS = getattr(config.S, 'GOOGLE_SALARY_EXCLUSIONS', '')
LISTINGS = getattr(config.S, 'LISTING_CARDS', [])
JOB_RX = [re.compile(p, re.I) for p in (
    r'https?://jobs\.lever\.co/[A-Za-z0-9._-]{2,40}/[0-9a-f-]{16,40}',
    r'https?://(?:job-)?boards\.greenhouse\.io/[A-Za-z0-9._-]{2,40}/jobs/\d+',
    r'https?://jobs\.ashbyhq\.com/[A-Za-z0-9._-]{2,40}/[0-9a-f-]{16,40}',
    r'https?://apply\.workable\.com/[A-Za-z0-9._-]+/j/[A-Za-z0-9_-]+',
    r'https?://jobs\.smartrecruiters\.com/[A-Za-z0-9._-]+/\d+(?:-[A-Za-z0-9%._~-]+)?',
    r'https?://[A-Za-z0-9.-]+\.myworkdayjobs\.com/(?:[A-Za-z0-9%._~-]+/)*job/(?:[A-Za-z0-9%._~-]+/)*[A-Za-z0-9%._~-]+',
    r'https?://[A-Za-z0-9.-]+\.teamtailor\.com/jobs/\d+(?:-[A-Za-z0-9%._~-]+)?',
    r'https?://[A-Za-z0-9.-]+\.recruitee\.com/(?:l/[A-Za-z0-9_-]+/)?o/[A-Za-z0-9%._~-]+',
    r'https?://[A-Za-z0-9.-]+\.breezy\.hr/p/[A-Za-z0-9%._~-]+',
    r'https?://ats\.rippling\.com/(?:[A-Za-z]{2}(?:-[A-Za-z0-9]{2,4})?/)?[A-Za-z0-9._-]+/jobs/[0-9a-f-]{16,40}',
)]
# The Lever and Ashby patterns are case-sensitive in the browser helper.
JOB_RX[0] = re.compile(JOB_RX[0].pattern)
JOB_RX[2] = re.compile(JOB_RX[2].pattern)


class Blocked(RuntimeError):
    pass


def queries():
    broad = [f'site:{h} {g}' for h in HOSTS for g in config.GOOGLE_QUERIES]
    added = [f'site:{h} {SEARCH_ROLES}' for h in EXTRA_HOSTS] if SEARCH_ROLES else []
    salary = ([f'site:{h} "remote" {SEARCH_ROLES} {SALARY_TERMS} {SALARY_EXCLUSIONS}'.strip()
               for h in SALARY_HOSTS] if SEARCH_ROLES else [])
    out = []
    for i in range(max(len(broad), len(added), len(salary))):
        for group in (salary, broad, added):
            if i < len(group):
                out.append(group[i])
    return ['https://www.google.com/search?q=' + quote(q, safe="-_.!~*'()") for q in dict.fromkeys(out)]


class Links(HTMLParser):
    def __init__(self, base):
        super().__init__()
        self.base, self.links, self.href, self.text = base, [], None, []

    def handle_starttag(self, tag, attrs):
        if tag == 'a':
            self.href = dict(attrs).get('href')
            self.text = []

    def handle_data(self, data):
        if self.href is not None:
            self.text.append(data)

    def handle_endtag(self, tag):
        if tag == 'a' and self.href is not None:
            self.links.append((urljoin(self.base, self.href), ' '.join(''.join(self.text).split())))
            self.href = None


def links(page):
    parser = Links(page.get('resolved_url') or page['url'])
    parser.feed(page.get('html') or '')
    return parser.links


def read(url):
    page = chrome_bridge.read(url)
    if page.get('blocked'):
        raise Blocked(page.get('error') or 'blocked')
    if page.get('error'):
        raise ValueError(page['error'])
    return page


def google_jobs(page):
    if '/sorry/' in page.get('resolved_url', '') or re.search(
            r'our systems have detected unusual traffic', page.get('body', ''), re.I):
        raise Blocked('google served /sorry/')
    targets = []
    for href, _ in links(page):
        parts = urlsplit(href)
        if parts.path == '/url':
            query = parse_qs(parts.query)
            href = (query.get('q') or query.get('url') or [href])[0]
        targets.append(href)
    text = unescape(page.get('html') or '') + '\n' + '\n'.join(targets)
    found = []
    for rx in JOB_RX:
        found += [m.group(0).replace('http:', 'https:', 1) for m in rx.finditer(text)]
    return list(dict.fromkeys(found))


def apply_url(page, own_host):
    """The employer URL behind a card's Apply link, without following it if it is external."""
    resolved = page.get('resolved_url', '')
    if resolved and own_host not in (urlsplit(resolved).hostname or ''):
        return resolved
    candidates = [href for href, text in links(page) if re.search(r'\bapply\b', text, re.I)]
    for href in candidates:
        if urlsplit(href).hostname and own_host not in urlsplit(href).hostname:
            return href
    for href in candidates:
        resolved = chrome_bridge.read(href).get('resolved_url', '')
        if resolved and own_host not in (urlsplit(resolved).hostname or ''):
            return resolved
    return ''


def cards(listing, own_host, pattern, folder, name):
    out = folder / f'{name}.json'
    if out.exists():
        return json.loads(out.read_text())
    page = read(listing)
    details = list(dict.fromkeys(h for h, _ in links(page) if re.fullmatch(pattern, urlsplit(h).path)))
    found = []
    for detail in details:
        try:
            url = apply_url(read(detail), own_host)
        except ValueError as error:
            print(f'{name}: {detail} unread: {error}', flush=True)
            continue
        if url:
            found.append(posting_url(url))
        else:
            print(f'{name}: {detail} has no employer link', flush=True)
    storage.write_json(out, found)
    print(f'{name}: {len(details)} cards, {len(found)} employer links', flush=True)
    return found


def folder_for_today():
    today = datetime.now(ZONE).date()
    CHECKPOINTS.mkdir(parents=True, exist_ok=True)
    for folder in sorted(CHECKPOINTS.iterdir(), reverse=True):
        if folder.name.isdigit() and datetime.fromtimestamp(int(folder.name), ZONE).date() == today:
            return folder
    folder = CHECKPOINTS / str(int(time.time()))
    folder.mkdir()
    return folder


def main():
    urls = queries()
    if not urls:
        print('GOOGLE_QUERIES in me/search.py is empty', flush=True)
        return 1
    folder = folder_for_today()
    today = datetime.fromtimestamp(int(folder.name), ZONE).date().isoformat()
    jobs = []
    number = 0
    try:
        for number, url in enumerate(urls, 1):
            checkpoint = folder / f'{number}.json'
            if not checkpoint.exists():
                storage.write_json(checkpoint, google_jobs(read(url)))
            jobs += json.loads(checkpoint.read_text())
            print(f'google {number}/{len(urls)}: {len(jobs)} links so far', flush=True)
    except Blocked as error:
        print(f'google blocked at query {number}: {error}', flush=True)
        runlog.record('google', False, why='google served /sorry/, unusual traffic')
        return 3
    except (ValueError, chrome_bridge.Unavailable) as error:
        print(f'google incomplete at query {number}: {error}', flush=True)
        return 1
    for listing, host, pattern, name in LISTINGS:
        try:
            jobs += cards(listing, host, pattern, folder, name)
        except (ValueError, Blocked, chrome_bridge.Unavailable) as error:
            print(f'{name} unavailable: {error}', flush=True)
    unique = list(dict.fromkeys(posting_url(u) for u in jobs))
    storage.write_json(config.STATE / f'harvest-{today}.json', {'jobs': unique})
    print(f'harvest-{today}.json: {len(unique)} unique URLs', flush=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
