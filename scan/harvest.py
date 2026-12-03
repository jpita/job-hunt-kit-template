#!/usr/bin/env python3
"""Collect posting URLs from Google through the Chrome bridge.

Each query in GOOGLE_QUERIES (me/search.py) runs once per host below.
One result page per query, never pagination: repeated pagination got the
Chrome session blocked. The bridge paces every page load.
Each page is saved as a checkpoint, so a rerun on the same day resumes at the
first missing page. The dated harvest file is written only when every page is saved.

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
import runlog
import storage

CHECKPOINTS = config.STATE / "google-harvest"
ZONE = ZoneInfo(config.TIMEZONE or "UTC")
HOSTS = ["jobs.lever.co", "boards.greenhouse.io", "job-boards.greenhouse.io", "jobs.ashbyhq.com"]
JOB_RX = [re.compile(p) for p in (
    r"https?://jobs\.lever\.co/[A-Za-z0-9._-]{2,40}/[0-9a-f-]{16,40}",
    r"https?://(?:job-)?boards\.greenhouse\.io/[A-Za-z0-9._-]{2,40}/jobs/\d+",
    r"https?://jobs\.ashbyhq\.com/[A-Za-z0-9._-]{2,40}/[0-9a-f-]{16,40}",
)]


class Blocked(RuntimeError):
    pass


def queries():
    out = [f"site:{h} {g}" for h in HOSTS for g in config.GOOGLE_QUERIES]
    return ["https://www.google.com/search?q=" + quote(q, safe="-_.!~*'()")
            for q in dict.fromkeys(out)]


class Links(HTMLParser):
    def __init__(self, base):
        super().__init__()
        self.base, self.links = base, []

    def handle_starttag(self, tag, attrs):
        href = dict(attrs).get("href")
        if tag == "a" and href:
            self.links.append(urljoin(self.base, href))


def google_jobs(page):
    if "/sorry/" in page.get("resolved_url", "") or re.search(
            r"our systems have detected unusual traffic", page.get("body", ""), re.I):
        raise Blocked("google served /sorry/")
    parser = Links(page.get("resolved_url") or page["url"])
    parser.feed(page.get("html") or "")
    targets = []
    for href in parser.links:
        parts = urlsplit(href)
        if parts.path == "/url":
            query = parse_qs(parts.query)
            href = (query.get("q") or query.get("url") or [href])[0]
        targets.append(href)
    text = unescape(page.get("html") or "") + "\n" + "\n".join(targets)
    found = [m.group(0).replace("http:", "https:", 1) for rx in JOB_RX for m in rx.finditer(text)]
    return list(dict.fromkeys(found))


def read(url):
    page = chrome_bridge.read(url)
    if page.get("blocked"):
        raise Blocked(page.get("error") or "blocked")
    if page.get("error"):
        raise ValueError(page["error"])
    return page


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
        print("GOOGLE_QUERIES in me/search.py is empty", flush=True)
        return 1
    folder = folder_for_today()
    today = datetime.fromtimestamp(int(folder.name), ZONE).date().isoformat()
    jobs = []
    number = 0
    try:
        for number, url in enumerate(urls, 1):
            checkpoint = folder / f"{number}.json"
            if not checkpoint.exists():
                storage.write_json(checkpoint, google_jobs(read(url)))
            jobs += json.loads(checkpoint.read_text())
            print(f"google {number}/{len(urls)}: {len(jobs)} links so far", flush=True)
    except Blocked as error:
        print(f"google blocked at query {number}: {error}", flush=True)
        runlog.record("google", False, why="google served /sorry/, unusual traffic")
        return 3
    except (ValueError, chrome_bridge.Unavailable) as error:
        print(f"google incomplete at query {number}: {error}", flush=True)
        return 1
    unique = list(dict.fromkeys(jobs))
    storage.write_json(config.STATE / f"harvest-{today}.json", {"jobs": unique})
    print(f"harvest-{today}.json: {len(unique)} unique URLs", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
