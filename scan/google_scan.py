#!/usr/bin/env python3
"""Judge the job pages Google returned. No company list, no board sweep.

Input is the JSON from harvest-google.js: a list of job page URLs. Each one is
read through its board API or public JobPosting metadata for the location and
full description, then judged with the same rules as rules.py.

Nothing is dropped. Every job Google returned appears in the report, sorted
into a bucket, so a wrong rule is visible rather than silent.

google-seen.json remembers the date each job URL was first seen. It never hides
anything: a job first seen today is tagged NEW and sorted to the top of its
bucket, and everything older stays listed underneath.

  python3 google_scan.py harvest.json
  python3 google_scan.py --all-known [harvest.json]
"""
import json, pathlib, re, sys, datetime, html, time, urllib.request, urllib.error
from urllib.parse import urlsplit

import config

import bodies
import judge as judging  # one place both scanners judge from
import rules  # the title and geography rules live there
import runlog
from run_limited import LinkWorker, serve_links
import storage
import compensation
import page_read
from posting_url import posting_url
import review_decisions

HERE = config.STATE
# Under the 3600 second step limit in daily-agent.sh, with room for one last read.
FALLBACK_SECONDS = 3000
SAVE_EVERY = 10
OUT = HERE / "google-report.html"
SEEN = HERE / "google-seen.json"
UA = {"User-Agent": "Mozilla/5.0"}

HOME = config.HOME_OR_ANYWHERE

JOB_URL = re.compile(
    r"https://(?:jobs\.lever\.co|(?:job-)?boards\.greenhouse\.io|jobs\.ashbyhq\.com)"
    r"/([A-Za-z0-9._-]+)/(?:jobs/)?([0-9a-f-]+|\d+)")


def posted_date(value):
    """Normalise board publication timestamps to YYYY-MM-DD."""
    if not value:
        return ""
    if isinstance(value, (int, float)):
        return str(datetime.datetime.fromtimestamp(
            value / 1000, datetime.timezone.utc).date())
    return str(value)[:10]


def parse(url):
    """(source, slug, job id) from a job page URL."""
    url = posting_url(url)
    m = JOB_URL.match(url)
    if not m:
        parts = urlsplit(url)
        host = (parts.hostname or '').lower()
        if parts.scheme not in ('http', 'https'):
            return None
        if host.endswith('.myworkdayjobs.com') and '/job/' in parts.path:
            path = parts.path.split('/job/', 1)[1].rstrip('/').removesuffix('/apply')
            if path:
                return 'page', host.split('.')[0], path.split('/')[-1]
        patterns = [
            ('apply.workable.com', r'^/([^/]+)/j/([^/]+)(?:/|$)', True),
            ('jobs.workable.com', r'^/view/([A-Za-z0-9_-]+)(?:/|$)', False),
            ('careers.airbnb.com', r'^/positions/(\d+)(?:/|$)', False),
            ('.zohorecruit.com', r'^/jobs/Careers/(\d+)(?:/|$)', False),
            ('jobs.smartrecruiters.com', r'^/([^/]+)/(\d+[^/]*)(?:/|$)', True),
            ('.teamtailor.com', r'^/jobs/(\d+[^/]*)(?:/|$)', False),
            ('.recruitee.com', r'^/(?:l/[^/]+/)?o/([^/]+)(?:/|$)', False),
            ('.breezy.hr', r'^/p/([^/]+)(?:/|$)', False),
            ('ats.rippling.com', r'^/(?:[a-z]{2}(?:-[a-z0-9]{2,4})?/)?([^/]+)/jobs/([0-9a-f-]{16,40})(?:/|$)', True),
        ]
        for domain, pattern, company_in_path in patterns:
            if not (host.endswith(domain) if domain.startswith('.') else host == domain):
                continue
            match = re.match(pattern, parts.path, re.I)
            if match:
                return ('page', match[1], match[2]) if company_in_path else (
                    'page', 'airbnb' if host == 'careers.airbnb.com' else host.split('.')[0], match[1])
        return None
    host = url.split("/")[2]
    src = ("lever" if "lever" in host
           else "greenhouse" if "greenhouse" in host else "ashby")
    return src, m.group(1), m.group(2)


def get(url):
    return public_json(url)


def public_json(url):
    try:
        with urllib.request.urlopen(
                urllib.request.Request(url, headers=UA), timeout=25) as r:
            return json.load(r)
    except Exception:
        return None


def fetch_lever(slug, jid, url):
    d = get(f"https://api.lever.co/v0/postings/{slug}/{jid}")
    if not d:
        return None
    cats = d.get("categories") or {}
    return dict(
        title=d.get("text", ""), url=url, company=slug, board_url=d.get("hostedUrl") or "",
        loc=" / ".join(cats.get("allLocations") or [cats.get("location", "")]),
        country=d.get("country") or "",
        remote=(d.get("workplaceType") == "remote"),
        body=judging.lever_body(d),
        pay=(d.get("salaryRange") or {}).get("text", ""),
        pay_ranges=compensation.lever(d.get('salaryRange')),
        posted=posted_date(d.get("createdAt")))


def fetch_greenhouse(slug, jid, url):
    d = get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{jid}")
    if not d:
        return None
    return dict(
        title=d.get("title", ""), url=url, company=slug, board_url=d.get("absolute_url") or "",
        loc=(d.get("location") or {}).get("name", ""), country="",
        body=rules.strip_greenhouse(d.get("content")), pay="",
        posted=posted_date(d.get("first_published")))


_ashby_cache = {}


def fetch_ashby(slug, jid, url):
    """Ashby has no per-job endpoint, so read the board once and match the id."""
    if slug not in _ashby_cache:
        d = get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=true")
        _ashby_cache[slug] = (d or {}).get("jobs", [])
    for j in _ashby_cache[slug]:
        if jid in j.get("jobUrl", ""):
            locs = [j.get("location", "")] + [
                s.get("location", "") for s in (j.get("secondaryLocations") or [])]
            return dict(
                title=j.get("title", ""), url=url, company=slug, board_url=j.get("jobUrl") or "",
                loc=" / ".join(x for x in locs if x), country="",
                remote=j.get("isRemote"),
                body=rules.strip(j.get("descriptionHtml")),
                pay=(j.get("compensation") or {}).get("compensationTierSummary") or "",
                pay_ranges=compensation.ashby(j.get('compensation')),
                posted=posted_date(j.get("publishedAt")))
    return None


FETCH = {"lever": fetch_lever, "greenhouse": fetch_greenhouse, "ashby": fetch_ashby}


def fetch_public(slug, jid, url):
    """Public posting endpoints for boards whose HTML can be an empty shell."""
    parts = urlsplit(posting_url(url))
    host = parts.hostname or ''
    title, body, loc, country, remote, posted = '', '', '', '', None, ''
    if host == 'apply.workable.com':
        data = get(f'https://apply.workable.com/api/v2/accounts/{slug}/jobs/{jid}') or {}
        title = data.get('title') or ''
        body = '\n'.join(rules.strip(data.get(field) or '')
                         for field in ('description', 'requirements', 'benefits'))
        places = data.get('locations') or [data.get('location') or {}]
        loc = ' / '.join(', '.join(str(p.get(k)) for k in ('city', 'region', 'country') if p.get(k))
                         for p in places if isinstance(p, dict))
        country = (data.get('location') or {}).get('country') or ''
        remote = data.get('remote')
        workplace = data.get('workplace')
        if isinstance(workplace, str) and workplace.lower() in ('hybrid', 'on-site', 'on_site', 'onsite'):
            loc = workplace.replace('_', '-') + ' / ' + loc
        published = data.get('published')
        posted = posted_date(published) if not isinstance(published, bool) else ''
    elif host == 'jobs.smartrecruiters.com':
        posting_id = jid.split('-', 1)[0]
        data = get(f'https://api.smartrecruiters.com/v1/companies/{slug}/postings/{posting_id}') or {}
        title = data.get('name') or ''
        sections = (data.get('jobAd') or {}).get('sections') or {}
        body = '\n'.join(rules.strip(section.get('text') or '')
                         for section in sections.values() if isinstance(section, dict))
        place = data.get('location') or {}
        loc = place.get('fullLocation') or ', '.join(str(place.get(k))
                for k in ('city', 'region', 'country') if place.get(k))
        country, remote = place.get('country') or '', place.get('remote')
        if place.get('hybrid'):
            loc = 'Hybrid / ' + loc
        posted = posted_date(data.get('releasedDate'))
    elif host.endswith('.myworkdayjobs.com') and '/job/' in parts.path:
        prefix, path = parts.path.split('/job/', 1)
        board = prefix.rstrip('/').split('/')[-1]
        endpoint = f'https://{host}/wday/cxs/{slug}/{board}/job/{path.rstrip("/").removesuffix("/apply")}'
        data = (get(endpoint) or {}).get('jobPostingInfo') or {}
        title, body = data.get('title') or '', rules.strip(data.get('jobDescription') or '')
        loc = ' / '.join(p for p in [data.get('location'), *(data.get('additionalLocations') or [])]
                         if isinstance(p, str) and p)
    elif host.endswith('.teamtailor.com'):
        feed = get(f'https://{host}/jobs.json') or {}
        for item in feed.get('items') or []:
            match = re.search(r'/jobs/(\d+)', item.get('url') or '')
            if not match or match[1] != jid.split('-', 1)[0]:
                continue
            node = item.get('_jobposting') or {}
            node = {**node, '@type': 'JobPosting', 'title': item.get('title') or node.get('title'),
                    'description': node.get('description') or item.get('content_html') or item.get('content_text')}
            return from_jsonld('<script type="application/ld+json">' + json.dumps(node) + '</script>', url, slug)
    if not title or not body.strip():
        return None
    if remote:
        loc = 'Remote / ' + loc
    return dict(url=url, company=slug, title=title, body=body, loc=loc,
                country=country, remote=remote, pay='', posted=posted)


TITLE_TAG = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
OG_TITLE = re.compile(r'<meta[^>]+property="og:title"[^>]+content="([^"]*)"', re.I)
LD_JSON = re.compile(
    r'<script[^>]+type="application/ld\+json"[^>]*>(.*?)</script>', re.I | re.S)
ASHBY_APPDATA = re.compile(r"window\.__appData\s*=\s*(\{)")


def chrome_markup(value):
    """Rebuild HTML parsers can read from Chrome evidence. Body stays text."""
    parts = []
    title = value.get('page_title') or ''
    if title:
        parts.append('<title>' + html.escape(title) + '</title>')
    for block in value.get('json_ld') or []:
        parts.append('<script type="application/ld+json">' + block + '</script>')
    if value.get('ashby_null'):
        parts.append('window.__appData = {"posting": null}')
    if value.get('html'):
        parts.append(value['html'])
    parts.append(value.get('body') or '')
    return '\n'.join(parts)


def page_state(url):
    """(status, final url, text, why Chrome did not read it) for a posting page."""
    url = posting_url(url)
    try:
        value = page_read.read(url)
    except page_read.Unavailable as error:
        return 0, url, '', str(error) or 'Chrome is not available'
    markup = chrome_markup(value)
    read = (value.get('resolved_url') and (value.get('http_status') or markup.strip())
            and not value.get('error'))
    unread = '' if read else value.get('error') or 'Chrome returned no page'
    return value.get('http_status') or 0, value.get('resolved_url') or url, markup, unread


def fetch_page(url):
    """(status, final url, text) for a posting page, read in signed-in Chrome."""
    return page_state(url)[:3]


def public_page(url):
    try:
        with urllib.request.urlopen(
                urllib.request.Request(url, headers=UA), timeout=25) as r:
            return r.status, r.geturl(), r.read(2000000).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        try:
            body = e.read(2000000).decode("utf-8", "replace")
        except Exception:
            body = ""
        return e.code, e.geturl(), body
    except Exception:
        return 0, url, ""


def page_title(page):
    m = OG_TITLE.search(page) or TITLE_TAG.search(page)
    if not m:
        return ""
    t = html.unescape(re.sub(r"\s+", " ", m.group(1))).strip()
    for junk in (" - Job Board", " | Job Board", " @ ", " - Lever", " | Greenhouse"):
        t = t.split(junk)[0]
    return t[:120]


def _place(node):
    """The locality strings inside a schema.org jobLocation, in order."""
    out = []
    for n in (node if isinstance(node, list) else [node]):
        if not isinstance(n, dict):
            continue
        a = n.get("address") or {}
        if not isinstance(a, dict):
            if isinstance(a, str):
                out.append(a)
            continue
        country = a.get('addressCountry')
        if isinstance(country, dict):
            country = country.get('name') or country.get('identifier')
        bits = [a.get("addressLocality"), a.get("addressRegion"), country]
        text = ", ".join(str(b) for b in bits if b)
        text = text or str(n.get('name') or '')
        if text:
            out.append(text)
    return out


def from_jsonld(page, url, slug):
    """A job dict built from the page's schema.org JobPosting, or None.

    Lever serves this on every live posting, including the ones whose public
    API answers 404, so it is the only way to read those.
    """
    for block in LD_JSON.findall(page):
        try:
            d = json.loads(block.strip(), strict=False)
        except json.JSONDecodeError:
            continue
        nodes = d if isinstance(d, list) else [d]
        while nodes:
            d = nodes.pop(0)
            if not isinstance(d, dict):
                continue
            graph = d.get('@graph')
            if isinstance(graph, list):
                nodes.extend(graph)
            kind = d.get('@type') or []
            if 'JobPosting' not in (kind if isinstance(kind, list) else [kind]):
                continue
            locs = _place(d.get("jobLocation"))
            locs.extend(_place(d.get('applicantLocationRequirements')))
            remote = d.get('jobLocationType') == 'TELECOMMUTE'
            if remote:
                locs.insert(0, "Remote")
            pay = d.get("baseSalary") or {}
            pay = pay[0] if isinstance(pay, list) and pay else pay
            val = pay.get("value") if isinstance(pay, dict) else {}
            money = ""
            ranges = []
            if isinstance(val, dict) and (val.get("minValue") or val.get("value")):
                low = val.get('minValue') or val.get('value')
                high = val.get('maxValue') or low
                code = pay.get('currency') or d.get('salaryCurrency') or 'unknown'
                unit = str(val.get('unitText') or '').lower()
                money = f'{code} {low}–{high} {unit}'.strip()
                try:
                    value = compensation.entry(low, high, code, unit, money)
                    if value:
                        ranges.append(value)
                except (ValueError, TypeError):
                    pass
            return dict(
                title=str(d.get("title") or "")[:200], url=url, company=slug,
                loc=" / ".join(dict.fromkeys(locs)), country="", remote=True if remote else None,
                body=rules.strip(d.get("description") or ""),
                pay=money, pay_ranges=ranges, posted=posted_date(d.get("datePosted")))
    return None


def _path(u):
    return u.split("?")[0].split("#")[0].split("/", 3)[-1].rstrip("/").lower()


def desktop_removed(url, final):
    requested, resolved = urlsplit(url), urlsplit(final)
    host = requested.hostname or ''
    if host != resolved.hostname or _path(url) != _path(final):
        return False
    try:
        page = page_read.read(posting_url(url))
    except page_read.Unavailable:
        return False
    body = page.get('body', '')
    if host.endswith('.myworkdayjobs.com') and '/job/' in requested.path:
        return any(line.strip() in (
            "The page you are looking for doesn't exist.", "La página que busca no existe."
        ) for line in body.splitlines())
    if host == 'jobs.lever.co':
        return "The job posting you're looking for might have closed, or it has been removed. (404 error)." in body
    if host.endswith('.breezy.hr'):
        return 'Position Closed' in body and 'Sorry, this position is no longer accepting candidates.' in body
    return False


def read_page(url, slug):
    """Read the public page when the board API would not answer.

    Returns ("live", job), ("closed", title) or ("unknown", title).

    A closed posting is never a plain 404: Greenhouse sends the visitor to the
    board root with ?error=true or to the company careers site, and Ashby
    serves its normal shell with posting:null. Each of those is proof the
    posting is gone, which is worth more than leaving the row unread.
    """
    status, final, page = fetch_page(url)
    if status == 0 and not page:
        return "unknown", ""
    title = page_title(page)
    api_board = parse(url)
    api_board = api_board and api_board[0] in FETCH
    if status == 404 and api_board:
        return "closed", title
    if status == 200 or (status == 0 and page):
        job = from_jsonld(page, url, slug)
        if job and job.get("title") and job.get('body'):
            return "live", job
        if desktop_removed(url, final):
            return "closed", title
        m = ASHBY_APPDATA.search(page)
        if api_board and m and re.search(r'"posting"\s*:\s*null', page):
            return "closed", title
        # Redirected off the posting's own path: the board sent the visitor to
        # a board root or a careers page because the posting is not there.
        redirected = _path(final) != _path(url)
        if api_board and (redirected or 'error=true' in final):
            return "closed", title
        body = rules.strip(page)
        if status == 200 and title and len(body) > 600 and not redirected:
            return "live", dict(url=url, company=slug, title=title, body=body,
                                loc="", country="", remote=None, pay="", posted="")
    return "unknown", title


CSS = """
:root{--bg:#14140f;--fg:#e8e6de;--muted:#93918a;--line:#2c2c26;
 --link:#7fb0ff;--warn:#d9b23a;--card:#1b1b16}
html{color-scheme:dark}
body{background:var(--bg);color:var(--fg);
 font:15px/1.5 -apple-system,system-ui,sans-serif;max-width:1040px;margin:0 auto;padding:40px 20px}
h1{font-size:22px;margin-bottom:4px}
.sub{color:var(--muted);margin-bottom:28px}
h2{font-size:16px;margin-top:34px;border-bottom:1px solid var(--line);padding-bottom:6px}
table{border-collapse:collapse;width:100%;background:var(--card);border-radius:6px;overflow:hidden}
td{padding:8px 12px;border-bottom:1px solid var(--line);vertical-align:top}
tr:last-child td{border-bottom:none}
td:first-child{color:var(--muted);white-space:nowrap;width:140px}
a{color:var(--link);text-decoration:none}a:hover{text-decoration:underline}
.why{color:var(--warn);font-size:13px;width:300px}
.count{color:var(--muted);font-weight:normal}
.empty{color:var(--muted);padding:8px 0}
.new{background:#2b5c2b;color:#d8f0d8;font-size:11px;font-weight:600;
 padding:1px 6px;border-radius:3px;margin-right:8px;vertical-align:1px}
tr.fresh td{background:#1d241d}
.seen{color:var(--muted);font-size:12px;white-space:nowrap;width:90px}
"""

SECTIONS = [
    ("clean", "Clean", "nothing against them"),
    ("check", "Worth a glance", "right role, only the arrangement is unclear"),
    ("level", "One level down", f"a real {config.ROLE_NOUN}, below the level you want"),
    ("notqa", "Wrong kind of role", f"not a {config.ROLE_NOUN}"),
    ("country", "Wrong country", "tied to a place you cannot work from"),
    ("blocked", "Legally impossible", "US persons, clearance, US-only"),
    ("closed", "Closed", "the board itself says the posting is gone"),
    ("failed", "Could not read", "likely closed, still listed by Google. Check by hand"),
]


def render(rows, queried, today):
    def table(items):
        if not items:
            return '<div class="empty">none</div>'
        # New first, then newest-first by the day it appeared. Nothing is cut.
        items = sorted(items, key=lambda x: (x["first_seen"], x["company"]),
                       reverse=True)
        out = []
        for r in items:
            fresh = r["first_seen"] == today
            why = html.escape("; ".join(r["hard"] + r["soft"]))
            tag = '<span class="new">NEW</span>' if fresh else ""
            when = "today" if fresh else r["first_seen"]
            out.append(
                f'<tr class="{"fresh" if fresh else ""}">'
                f'<td>{html.escape(r["company"])}</td>'
                f'<td>{tag}<a href="{html.escape(r["url"])}" target="_blank">'
                f'{html.escape(r["title"] or r["url"])}</a></td>'
                f'<td class="why">{why}</td>'
                f'<td class="seen">{when}</td></tr>')
        return f"<table>{''.join(out)}</table>"

    parts = []
    for key, name, note in SECTIONS:
        items = [r for r in rows if rules.canonical_bucket(r["bucket"]) == key]
        n_new = len([r for r in items if r["first_seen"] == today])
        extra = f", {n_new} new" if n_new else ""
        parts.append(f'<h2>{name} <span class="count">({len(items)}{extra})</span> '
                     f'&mdash; {note}</h2>{table(items)}')

    return (f'<!doctype html><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>Job scan, from Google</title><style>{CSS}</style>'
            f'<h1>Job scan, from Google</h1>'
            f'<div class="sub">{datetime.date.today():%d-%m-%Y} &middot; '
            f'{queried} job pages returned by Google &middot; '
            f'{len(rows)} judged, none hidden &middot; '
            f'{len([r for r in rows if r["first_seen"] == today])} new today</div>'
            + "".join(parts))


def read_posting(request):
    url, (src, slug, jid), *api_only = request
    fetcher = FETCH.get(src, fetch_public)
    try:
        job = fetcher(slug, jid, url)
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
        print(f'  ! Posting endpoint failed; trying the page: {url}: {error}', file=sys.stderr)
        job = None
    if job and job.get('title') and job.get('body'):
        return 'live', job
    if api_only:
        return 'unknown', ''
    return read_page(url, slug)


def main(read_link=read_posting):
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    fallback = sys.argv[1] == "--all-known"
    failed_searches = []
    failed_listings = []
    if fallback:
        if not SEEN.exists():
            sys.exit("No Google history to refresh.")
        known = sorted((r for r in json.loads(SEEN.read_text()) if not r.get("closed")),
                       key=lambda r: r.get("checked", ""))
        urls = []
        if len(sys.argv) > 2 and pathlib.Path(sys.argv[2]).exists():
            urls = json.loads(pathlib.Path(sys.argv[2]).read_text())["jobs"]
        urls += [r["url"] for r in known]
    else:
        d = json.loads(pathlib.Path(sys.argv[1]).read_text())
        urls = d.get("jobs", d) if isinstance(d, dict) else d
        if isinstance(d, dict):
            failed_searches = d.get("failed_searches") or []
            failed_listings = d.get("failed_listings") or []
    urls = list(dict.fromkeys(urls))
    today = str(datetime.date.today())
    print(f"{len(urls)} job pages from Google", file=sys.stderr)

    # Carry the first-seen date forward. A URL missing from today's search is
    # kept, not dropped, so the report never loses a job it once showed.
    history = {}
    if SEEN.exists():
        for r in json.loads(SEEN.read_text()):
            history[r["url"]] = r

    store = bodies.load()
    rows = []
    unverified_closed = set()
    kept_unread = set()
    confirmed_closed = set()
    timed_out = 0
    left = 0
    started = time.monotonic()

    def all_rows():
        done = {r["url"] for r in rows}
        if fallback:
            for r in rows:
                r["checked"] = today
        return rows + [r for u, r in history.items() if u not in done]

    for i, url in enumerate(urls, 1):
        if fallback:
            if time.monotonic() - started >= FALLBACK_SECONDS:
                left = len(urls) - i + 1
                print(f"  time budget reached: {left} known job pages left", file=sys.stderr)
                break
            if rows and len(rows) % SAVE_EVERY == 0:
                storage.write_json(SEEN, all_rows(), indent=1)
                bodies.save(store)
        previous = history.get(url, {})
        first = previous.get("first_seen", today)
        posted = previous.get("posted", "")
        p = parse(url)
        if not p:
            if previous:
                rows.append({**previous, "read_failed": today, "read_error": "URL shape not recognised"})
                kept_unread.add(url)
                continue
            rows.append(dict(company="?", title="", url=url, bucket="failed",
                             hard=[], soft=["URL shape not recognised"],
                             first_seen=first, posted=posted, pay="",
                             closed=""))
            continue
        _, slug, _ = p
        reason = "the board API and the page both refused"
        known_closed = bool(previous.get('closed') and previous.get('closure_evidence'))
        try:
            state, found = read_link((url, p, 'api') if known_closed else (url, p))
        except TimeoutError as error:
            timed_out += 1
            reason = str(error)
            print(f'  ! {url}: {reason}', file=sys.stderr, flush=True)
            state, found = 'unknown', previous.get('title', '')
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
            print(f'  ! Posting page unreadable; retaining for review: {url}: {error}', file=sys.stderr)
            state, found = 'unknown', previous.get('title', '')
        if i % 25 == 0:
            print(f"  {i}/{len(urls)} checked ({timed_out} timed out)", file=sys.stderr, flush=True)
        if known_closed and state != "live":
            rows.append({**previous, "bucket": "closed"})
            confirmed_closed.add(url)
            continue
        if state != "live":
            # Keep verified closures until there is fresh live evidence.
            if state == "unknown" and previous.get("closed"):
                rows.append({**previous, "bucket": "closed"})
                unverified_closed.add(url)
                continue
            if state == "unknown" and previous:
                rows.append({**previous, "title": previous.get("title") or found,
                             "read_failed": today, "read_error": reason})
                kept_unread.add(url)
                continue
            rows.append(dict(
                company=slug, title=found or previous.get("title", ""), url=url,
                bucket="closed" if state == "closed" else "failed",
                hard=[], soft=["the board no longer serves this posting" if state == "closed" else reason],
                first_seen=first, posted=posted, pay=previous.get("pay", ""),
                closed=today if state == "closed" else "",
                **{field: previous[field] for field in ("loc", "home", "alt_url") if previous.get(field)}))
            if state == "closed":
                rows[-1]["closure_evidence"] = {"posting_removed": True, "verified_navigation": True}
            continue
        job = found
        bodies.put(store, url, job)
        bucket, hard, soft = judging.judge(job)
        rows.append(dict(company=slug, title=job["title"], url=url,
                         loc=job.get("loc") or "",
                         home=bool(HOME.search(
                             f'{job["title"]} {job.get("loc","")} {job["body"]}')),
                         bucket=bucket, hard=hard, soft=soft, first_seen=first,
                         posted=job.get("posted") or posted,
                         pay=rules.salary(job.get("pay", ""), job["body"]),
                         closed=""))

    # A partial outage must not replace the previous history with hundreds of
    # unreadable rows or claim a successful Google scan.
    unread_urls = unverified_closed | kept_unread
    read_ok = sum(r["bucket"] != "failed" and r["url"] not in unread_urls
                  for r in rows)
    checked = len(urls) - left - len(confirmed_closed)
    minimum = (checked + 1) // 2 if checked or confirmed_closed else 1
    # Retain new discoveries even when an outage prevents publishing this
    # batch. The review queue also retries unchanged URLs that failed to read.
    import scan_agent_state
    pending = scan_agent_state.load(strict=True)
    reviews = review_decisions.load() if fallback else {}
    incomplete_reason = 'Google source check incomplete; full posting review required.'
    for index, row in enumerate(rows):
        clean = posting_url(row['url'])
        if clean != row['url']:
            row['alt_url'] = clean
        previous = history.get(row['url'], {})
        key = scan_agent_state.identity(row['url'])
        unread = row['bucket'] == 'failed' or row['url'] in unread_urls
        review = reviews.get(key) or {}
        if review.get('bucket') and review.get('access_status') not in ('unread', 'partial'):
            unchanged = (not row.get('closed') and row['url'] in store
                         and review_decisions.covers(review, bodies.as_job(row['url'], store[row['url']])))
            if unread or unchanged:
                old = pending.get(key, {})
                if old.get('reason') == incomplete_reason and not old.get('recheck') and old.get('status') == 'pending':
                    pending.pop(key)
                if row['url'] in unverified_closed and previous:
                    rows[index] = previous
                continue
        if row.get('closed') and previous.get('closed') and previous.get('closure_evidence'):
            continue
        if read_ok - len(confirmed_closed) < minimum or unread:
            pending[key] = {**pending.get(key, {}), 'url': row['url'], 'status': 'pending',
                            'reason': incomplete_reason,
                            'fresh_required': True,
                            'row': {**previous, **row}}
    scan_agent_state.save(pending)
    if read_ok - len(confirmed_closed) < minimum:
        if store:
            bodies.save(store)
        runlog.record("google", ok=False, why=f"only {read_ok} of {len(urls)} current pages could be read",
                      urls_in=len(urls), read_ok=read_ok, timed_out=timed_out)
        print(f"  ! Google processing incomplete: {read_ok} of {len(urls)} pages read",
              file=sys.stderr)
        return 1

    # Anything seen before but absent from today's search stays in the report.
    judged = len(rows)
    rows = all_rows()
    carried = rows[judged:]

    storage.write_text(OUT, render(rows, len(urls), today))
    storage.write_json(SEEN, rows, indent=1)
    bodies.save(store)
    n_new = len([r for r in rows if r["first_seen"] == today])
    for key, name, _ in SECTIONS:
        items = [r for r in rows if r["bucket"] == key]
        new = len([r for r in items if r["first_seen"] == today])
        print(f"  {name}: {len(items)}" + (f" ({new} new)" if new else ""))
    print(f"  {n_new} new today, {len(carried)} carried from earlier runs")

    why = 'Google search was blocked. Only known jobs were refreshed.' if fallback else ''
    if failed_searches:
        why = f'Google search incomplete: searches {", ".join(map(str, failed_searches))} failed'
    if failed_listings:
        why += ('; ' if why else '') + 'listing pages not read: ' + ', '.join(failed_listings)
    runlog.record("google", ok=not why, why=why,
                  urls_in=len(urls), judged=len(rows), read_ok=read_ok, timed_out=timed_out,
                  new=n_new, carried=len(carried), left=left)
    print(OUT)
    return 0


if __name__ == "__main__":
    if sys.argv[1:] == ['--link-worker']:
        serve_links(read_posting)
    else:
        with LinkWorker(pathlib.Path(__file__).resolve(), prepare=page_read.keep) as worker:
            sys.exit(main(worker.request))
