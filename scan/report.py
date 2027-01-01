#!/usr/bin/env python3
"""One report from both scanners.

  board-seen.json    every posting on the 750+ boards in companies.txt
  google-seen.json   every job page Google returned for the role keywords

Neither source is a superset of the other. Measured once: the board
sweep found 6 clean roles, Google found 4, and only one was in both. So both
run, and this merges them.

Nothing is hidden. Every job either scanner saw appears here, tagged with where
it came from and the day it first showed up.
"""
import base64, contextlib, fcntl, functools, hashlib
import datetime, html, json, os, pathlib, pickle, re, time
from urllib.parse import parse_qsl, urlencode, urlsplit
from zoneinfo import ZoneInfo

import bodies
import claude_login
import compensation
import salary_boards
import salary_rates
import config

import judge
import marks as feedback
import places
from posting_url import posting_title, posting_url
import rank
import review_decisions
import rule_reports
import rules
import runlog
import scan_agent_state
import storage

HERE = config.STATE
OUT = HERE / "report.html"
OUT_NO = HERE / "report-rejected.html"
OUT_SALARY = HERE / "salary-boards.html"
# The jobs of the last build. serve.py puts your marks on them, so a click needs no build.
ROWS = HERE / "report-rows.pickle"
BOARD = HERE / "board-seen.json"
GOOGLE = HERE / "google-seen.json"

GEO = ("location:", "board says country", "body says based in")
OFF_TITLE = f"title is not a {config.TARGET_LABEL}"

LINKEDIN = bool(getattr(config.S, "LINKEDIN_SCAN", False))
if LINKEDIN:
    import linkedin_scan
    LINKEDIN_KEYS = tuple(linkedin_scan.SOURCES)
else:
    LINKEDIN_KEYS = ()
# Extra report sections, in reading order: {bucket: (title, note)}. A bucket
# that a private source writes and that is not listed here still gets a
# section, titled from the bucket name.
EXTRA_SECTIONS = dict(getattr(config.S, "EXTRA_SECTIONS", {}))
# Home-and-remote rows move to this bucket on the dashboard. "" keeps them where they are.
HOME_REMOTE_BUCKET = getattr(config.S, "HOME_REMOTE_BUCKET", "")
AGENT_NAME = getattr(config.S, "AGENT_NAME", "Agent")
REVIEW_NAME = AGENT_NAME if AGENT_NAME.lower().endswith("review") else AGENT_NAME + " review"
SOURCE_PENDING_REASON = getattr(config.S, "SOURCE_PENDING_REASON",
                                "Waiting for a review of the full posting")
SOURCE_NOT_CHECKED = getattr(config.S, "SOURCE_NOT_CHECKED", "Not checked yet")
ONSITE_WORDS = getattr(config.S, "ONSITE_WORDS", r"hybrid|on[- ]?site")
ONSITE = re.compile(r"\b(?:" + ONSITE_WORDS + r")\b", re.I)
AGGREGATORS = tuple(n.lower() for n in getattr(config.S, "HIDE_AGGREGATORS", ()))
SIDE_LINKS = tuple(getattr(config.S, "SIDE_LINKS", ()))
HOME_CHIP_TITLE = getattr(config.S, "HOME_CHIP_TITLE", "")
REPORTED_CHECK = bool(getattr(config.S, "REPORTED_CHECK", False))



# A report is only as fresh as the scan behind it. Anything older than two
# days is called out, and a failure newer than the last success is called out
# loudest: a regenerated file must never read as a successful search.
STALE_WARN, STALE_BAD = 2, 4
BOARD_LOG = HERE / "boards-read.json"


def job_finished_html():
    """Only the wrapper's completion record can advance this timestamp."""
    finished = runlog.last("daily", ok_only=False)
    try:
        when = datetime.datetime.fromisoformat(finished["when"])
        if when.tzinfo is None:
            raise ValueError("completion time needs a timezone")
        local = when.astimezone(ZoneInfo(config.TIMEZONE or "UTC"))
    except (KeyError, TypeError, ValueError):
        return '<div class="job-finished">job finished at: —</div>'
    label = local.strftime("%d %b %Y · %H:%M")
    status = " · with errors" if not finished.get("ok") else ""
    return (f'<div class="job-finished">job finished at: '
            f'<time datetime="{local.isoformat()}" title="{html.escape(config.TIMEZONE or "UTC")} time">'
            f'{label}</time>{status}</div>')
# Every board should be read once a week. Two rotations without one means it
# is failing quietly, because a board that never answers never gets a date.
BOARD_STALE = 15


def stale_boards(today):
    """(how many boards are overdue, the worst gap in days)."""
    try:
        log = json.loads(BOARD_LOG.read_text())
    except (OSError, json.JSONDecodeError):
        return 0, None
    gaps = [g for g in (runlog.age_days(d, today) for d in log.values())
            if g is not None]
    if not gaps:
        return 0, None
    return len([g for g in gaps if g > BOARD_STALE]), max(gaps)


SOURCE_LABELS = {"login": "Claude login",
                 "boards": "Direct board scan", "google": "Google scan", "discovery": "Board discovery",
                 "linkedin": "LinkedIn scan", "agent_check": "Agent review", "review": "Posting review",
                 "verification": "Job link verification", "reported": "Reported job check"}
# A longer queue of unreviewed jobs is shown as a warning.
BACKLOG_WARN = 50


def health_kinds():
    """(kind, label) for both scans and every other source that has recorded a run."""
    off = {"report", "rejudge", "daily", "gmail"}
    if not LINKEDIN:
        off.add("linkedin")
    if not REPORTED_CHECK:
        off.add("reported")
    ran = [r.get("kind") for r in runlog.load()]
    # The Claude login goes first: with no login, every Chrome step below it fails.
    kinds = dict.fromkeys([*(["login"] if "login" in ran else []), "boards", "google",
                           *(k for k in SOURCE_LABELS if k in ran), *ran])
    return [(k, SOURCE_LABELS.get(k) or k.replace("_", " ").capitalize())
            for k in kinds if k and k not in off]


def health(today):
    """One row per source: what it says, and how alarming it is."""
    items, worst = [], "ok"
    rank = {"ok": 0, "warn": 1, "bad": 2}

    for kind, label in health_kinds():
        ok_run = runlog.last(kind, ok_only=True, completed_only=True)
        any_run = runlog.last(kind, ok_only=False, completed_only=True)
        age = runlog.age_days(ok_run.get("when"), today)

        if age is None:
            state, when = "bad", "never completed"
        else:
            state = ("ok" if age <= 1 else
                     "warn" if age < STALE_BAD else "bad")
            when = ("today" if age == 0 else "yesterday" if age == 1
                    else f"{age} days ago")
            if age >= STALE_WARN:
                state = "warn" if age < STALE_BAD else "bad"

        note = ""
        # A failure the success does not cover is the thing worth shouting.
        if any_run and not any_run.get("ok") and (
                not ok_run or any_run["when"] > ok_run["when"]):
            state = "bad"
            note = (f'{any_run.get("why") or "last attempt failed"} · last run '
                    f'{any_run["when"][:16].replace("T", " ")}')
        elif kind == "boards":
            # "the scan ran today" is not "the boards are fresh": rotation
            # reads a seventh of them, so a board can be a week behind and a
            # permanently failing one never gets read at all.
            stale, oldest = stale_boards(today)
            bits = []
            if ok_run.get("boards_failed"):
                bits.append(f'{ok_run["boards_failed"]} of '
                            f'{ok_run["boards_failed"] + ok_run.get("boards_ok", 0)} '
                            f'did not answer')
            if stale:
                state = "warn" if state == "ok" else state
                bits.append(f"{stale} board(s) unread for {oldest} days")
            elif oldest is not None:
                bits.append(f"every board read within {oldest} days")
            note = ", ".join(bits)
        elif kind == "google" and ok_run.get("read_ok") is not None:
            note = (f'{ok_run["read_ok"]} of {ok_run.get("urls_in", 0)} '
                    f'job pages could be read')
        elif kind == "login":
            note = ok_run.get("why") or ""
            if state == "ok" and ok_run.get("days_left", claude_login.WARN_DAYS) < claude_login.WARN_DAYS:
                state = "warn"
        elif kind == "agent_check" and ok_run.get("pending"):
            note = f'{ok_run["pending"]} job(s) awaiting review'
            if state == "ok" and ok_run["pending"] > BACKLOG_WARN:
                state = "warn"
        else:
            note = ok_run.get("why") or ""

        items.append(dict(label=label, when=when, note=note, state=state,
                          stamp=(ok_run.get("when") or "")[:16].replace("T", " ")))
        if rank[state] > rank[worst]:
            worst = state
    return items, worst


def health_html(today):
    items, worst = health(today)
    cells = "".join(
        f'<div class="hcell {i["state"]}"><span class="hlabel">{i["label"]}</span>'
        f'<span class="hwhen">{html.escape(i["when"])}</span>'
        f'<span class="hnote">{html.escape(i["note"] or i["stamp"] or "")}</span></div>'
        for i in items)
    return f'<section class="health {worst}" aria-label="Scan freshness">{cells}</section>'


def row_for(url):
    """One row by url, or {}. serve.py uses it so a wrong-bucket report
    records the reasons the report actually shows, not what a page sent."""
    for r in load():
        if r["url"] == url:
            return r
    return {}


def bucket_of(hard, soft):
    """judge.py decides this, so the page and the scanners cannot disagree."""
    return judge.bucket_for(hard, soft)


TRACKING = re.compile(r"utm_\w+|hss_channel|gh_src|jobboardsource|lang|language|hl|ref|source", re.I)
# These job sites read the employer name in the path without regard to case.
ANY_CASE_HOSTS = ("jobs.ashbyhq.com", "jobs.lever.co", "jobs.smartrecruiters.com")


def plain_url(url):
    """One spelling of a posting link: no tracking query, suffix or slug case."""
    parts = urlsplit(posting_url(url))
    host = parts.netloc.lower()
    path = parts.path
    if host in ANY_CASE_HOSTS:
        slug, slash, rest = path.lstrip("/").partition("/")
        path = "/" + slug.lower() + slash + rest
    query = parts.query
    pairs = parse_qsl(query, keep_blank_values=True)
    if any(TRACKING.fullmatch(key) for key, _ in pairs):
        query = urlencode([(k, v) for k, v in pairs if not TRACKING.fullmatch(k)])
    return parts._replace(netloc=host, path=path, query=query).geturl()


_UUID = r"([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})"
# The number stays the same when the link has another language, slug, employer name or host.
POSTING_IDS = [(site, re.compile(pattern, re.I)) for site, pattern in (
    ("greenhouse", r"https?://(?:job-)?boards(?:\.eu)?\.greenhouse\.io/[^/]+/jobs/(\d+)(?:[/?#]|$)"),
    ("greenhouse", r"https?://(?:job-)?boards(?:\.eu)?\.greenhouse\.io/embed/job_app\?(?:[^#]*&)?token=(\d+)"),
    ("greenhouse", r"https?://[^?#]+\?(?:[^#]*&)?gh_jid=(\d+)"),
    ("ashby", r"https?://jobs\.ashbyhq\.com/[^/]+/" + _UUID),
    ("lever", r"https?://jobs(?:\.eu)?\.lever\.co/[^/]+/" + _UUID),
    ("rippling", r"https?://ats\.rippling\.com/(?:[^/]+/)+jobs/" + _UUID),
    ("workday", r"https?://([^/]+\.myworkdayjobs\.com)/(?:[^/?#]+/)*job/(?:[^/?#]+/)*[^/?#_]*_([^/?#]*\d[^/?#]*)/?(?:[?#]|$)"),
    ("gupy", r"https?://([^/]+\.gupy\.io)/jobs/(\d+)"),
    ("linkedin", r"https?://(?:[^/]+\.)?linkedin\.com/jobs/view/(?:[^/?#]*-)?(\d{6,})(?:[/?#]|$)"),
    # A company page of a Greenhouse job, with the gh_jid part of its link left out.
    ("greenhouse", r"https?://[^/?#]+/(?:[^?#]+/)?(?:careers|jobs?)/(\d{10})/?(?:[?#]|$)"),
)]
GUPY_LINK = re.compile(r"https?://([^/]+\.gupy\.io)/job/([\w-]+)", re.I)


@functools.lru_cache(maxsize=None)
def job_identity(url):
    """Treat every link to one posting as one posting: the number that the job site gave it."""
    url = plain_url(url)
    for site, pattern in POSTING_IDS:
        m = pattern.match(url)
        if m:
            return (site, *(part.lower() for part in m.groups()))
    m = GUPY_LINK.match(url)
    if m:
        try:
            job = json.loads(base64.urlsafe_b64decode(m[2] + "=" * (-len(m[2]) % 4)))["jobId"]
            return ("gupy", m[1].lower(), str(job))
        except (ValueError, KeyError, TypeError):
            pass
    return ("url", url)


UNKNOWN_COMPANIES = ("", "?", "not stated", "não informada")


def link_identity(url):
    """Every spelling of one link. A filter verdict covers this much, your own mark covers the posting."""
    return review_decisions.identity(plain_url(url))


def role_identity(row):
    """Use the same role boundary for duplicate display and applications."""
    if row.get("url") and (not row["title"].strip()
                           or row["company"].strip().casefold() in UNKNOWN_COMPANIES):
        return (row["url"], "")
    company = row["company"].strip().casefold()
    return (re.sub(r"[\W_]+", "", company) or company,
            " ".join(row["title"].casefold().split()))


def role_key(row):
    """The opening, when load() compared the ads. Else the role."""
    return row.get("opening") or role_identity(row)


# Two copies of one ad can name another city. Two openings of one company share most of their
# text too, so what counts is how many five-word pieces the shorter ad has of its own.
OWN_PIECES, SAME_SHARE, ENOUGH_PIECES = 30, 0.9, 40
LINKEDIN_AD = re.compile(r"\n\s*(?:About the job|Sobre a vaga)\s*\n(.*?)(?=\n\s*(?:Set alert for similar jobs|"
                         r"About the company|Sobre a empresa)\s*\n|\Z)", re.S)


# What a closed page or a list of jobs has in the place of a title.
NOT_A_TITLE = re.compile(r"not found\b|(?:open |job |all )?(?:jobs?|roles|openings|positions|careers)\s*(?:\||$)")


def name_parts(row):
    """Company and title. A tab title such as "QA Lead | Acme" gives the company when the row has none."""
    title, _, tail = (part.strip() for part in row["title"].rpartition("|"))
    company, end = (re.sub(r"[\W_]+", "", text.casefold()) for text in (row["company"], tail))
    unknown = row["company"].strip().casefold() in UNKNOWN_COMPANIES
    if title and end and (unknown or end == company):
        return end, " ".join(title.casefold().split()), unknown
    return "" if unknown else company, " ".join(row["title"].casefold().split()), unknown


# The last comparison of each title. A long review run loads the rows many times and changes one job each time.
_compared = {}


def set_openings(rows, cache):
    """Compare the ads that have the same title. One opening can have many links.

    The same title at one company can also be two openings, so the texts decide.
    With no text to compare, both show.
    """
    found = {}
    for r in rows:
        r["opening"], r["text"] = ("link", r["url"]), r["url"]
        company, title, unknown = name_parts(r)
        name = re.sub(r"[\W_]+", "", title)
        if title and company and name != company and not NOT_A_TITLE.match(title):
            found.setdefault(title, []).append((r, company))

    def read(url):
        text = rules.strip((cache.get(url) or {}).get("body") or "")
        ad = LINKEDIN_AD.search(text) if "linkedin.com/" in url else None
        words = re.findall(r"\w+", (ad[1] if ad else text).casefold())
        return words, {tuple(words[i:i + 5]) for i in range(len(words) - 4)}

    def place(r):
        return " ".join(((cache.get(r["url"]) or {}).get("loc") or r.get("loc") or "").casefold().split())

    def alike(company, ad, other_company, other_ad):
        """The share of the shorter ad that the other one has. 0 is another opening."""
        short, long = sorted((company, other_company), key=len)
        if not long.startswith(short) or (short != long and len(short) < 5):
            return 0
        fewer, shared = min(len(ad), len(other_ad)), len(ad & other_ad)
        if fewer < ENOUGH_PIECES or fewer - shared > OWN_PIECES or shared < SAME_SHARE * fewer:
            return 0
        return shared / fewer

    for title, same in found.items():
        if len(same) == 1:
            continue
        asked = sorted((r["url"], company, r["first_seen"], place(r), (cache.get(r["url"]) or {}).get("body") or "")
                       for r, company in same)
        asked = hashlib.sha256(repr(asked).encode("utf-8", "surrogatepass")).digest()
        known, answer = _compared.get(title, (None, None))
        if known == asked:
            for r, _ in same:
                r["opening"], r["text"] = answer[r["url"]]
            continue
        texts = {r["url"]: read(r["url"]) for r, _ in same}
        openings = {}
        for r, company in sorted(same, key=lambda item: (item[0]["first_seen"], item[0]["url"])):
            words, ad = texts.get(r["url"], ("", set()))
            best = 0
            for key, links in openings.items():
                # It must match every link, or small changes one after the other join two jobs.
                shares = [alike(company, ad, other, texts[old["url"]][1]) for old, other in links]
                if min(shares) > 0 and max(shares) > best:
                    best, r["opening"] = max(shares), key
                    r["text"] = next((old["text"] for old, _ in links if place(r) and place(r) == place(old)
                                      and words == texts[old["url"]][0]), r["url"])
            openings.setdefault(r["opening"], []).append((r, company))
        _compared[title] = asked, {r["url"]: (r["opening"], r["text"]) for r, _ in same}


def is_jobgether(row):
    """Rows from an aggregator named in HIDE_AGGREGATORS are left out of the lists."""
    if not AGGREGATORS:
        return False
    url = urlsplit(row["url"])
    host = (url.hostname or "").lower()
    return any(row["company"].strip().lower() == name
               or host == name + ".com" or host.endswith("." + name + ".com")
               or (host == "jobs.lever.co" and url.path.lower().startswith(f"/{name}/"))
               for name in AGGREGATORS)


def private_sources():
    """{source name: {url: listing}} from every STATE/sources/<name>.json."""
    found = {}
    for path in sorted((HERE / "sources").glob("*.json")):
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            found[path.stem] = data
    return found


def private_buckets(rows):
    """Buckets no built-in section owns, in the order the rows show them."""
    known = {key for key, _, _ in SECTIONS}
    found = []
    for r in rows:
        if r["bucket"] not in known and r["bucket"] not in found and r["bucket"] != "awaiting":
            found.append(r["bucket"])
    return found


def source_buckets(rows):
    """Buckets whose rows come from a source, not from the rules."""
    keys = list(EXTRA_SECTIONS) + (list(LINKEDIN_KEYS) if LINKEDIN else [])
    return keys + [b for b in private_buckets(rows) if b not in keys]


def shown_note(mark):
    return re.sub(r"^Luna (?:country )?review (?=\(\d{4}-)", REVIEW_NAME + " ", mark.get("note", ""), flags=re.M)


APPLIED_BEFORE = "Check application history: previously applied at this company"


def marks_finder(marks):
    """The mark that decides for a link. Yours covers the posting, a filter verdict covers the link."""
    marks_by_job, marks_by_link = {}, {}
    # A mark you made beats every review. Of the rest, the newest one decides.
    def weight(mark):
        return (mark.get("state") in ("applied", "wont"), mark.get("date", ""), feedback.is_handled(mark))

    for url, mark in marks.items():
        for found, key in ((marks_by_job, job_identity(url)), (marks_by_link, link_identity(url))):
            if key not in found or weight(mark) >= weight(found[key]):
                found[key] = mark

    def find(url):
        alias = marks_by_job.get(job_identity(url)) or {}
        if alias.get("state") not in ("applied", "wont"):
            alias = marks_by_link.get(link_identity(url)) or {}
        own = marks.get(url)
        # A newer review of another spelling also ends an older filter verdict on this one.
        return alias if feedback.is_handled(alias) or feedback.is_handled(own) else (own or alias)

    return find


@functools.lru_cache(maxsize=None)
def pay_ranges(pay, body, ranges):
    return compensation.extract(pay, body, json.loads(ranges))


def load(include_verification=True, include_reviews=True, *, dashboard=False, review_sources=False, salary=True,
         marks=None, reports=None):
    """Merge history, saved reviews and, when requested, discovered postings."""
    marks = feedback.load() if marks is None else marks
    mark_of = marks_finder(marks)
    rows = {}

    if BOARD.exists():
        for url, v in json.loads(BOARD.read_text()).items():
            hard, soft = v.get("blocked", []), v.get("check", [])
            closed = v.get("closed", "")
            rows[url] = dict(
                company=v.get("company", "?"), src=v.get("src", ""), url=url,
                title=posting_title(url, v.get("title", ""), v.get("company")),
                hard=hard, soft=soft,
                # The board no longer lists it. That outranks every other
                # verdict: a role you cannot apply to is not worth reviewing.
                bucket="closed" if closed else bucket_of(hard, soft),
                first_seen=v.get("date", ""), sources={"boards"},
                pay=v.get("pay", ""), posted=v.get("posted", ""),
                loc=v.get("loc", ""), home=bool(v.get("home") or v.get("latam")),
                moved_from=v.get("moved_from", ""), moved_on=v.get("moved_on", ""),
                closed=closed, closure_evidence=v.get('closure_evidence'), alt_url=v.get("alt_url", ""),
                link_broken=v.get("link_broken", ""))

    if GOOGLE.exists():
        for r in json.loads(GOOGLE.read_text()):
            url = r["url"]
            if url in rows:
                rows[url]["sources"].add("google")
                if not rows[url].get("alt_url"):
                    rows[url]["alt_url"] = r.get("alt_url", "")
                if not rows[url].get("pay"):
                    rows[url]["pay"] = r.get("pay", "")
                if not rows[url].get("loc"):
                    rows[url]["loc"] = r.get("loc", "")
                rows[url]["home"] = (rows[url].get("home")
                                     or bool(r.get("home") or r.get("latam")))
                google_posted = r.get("posted", "")
                if google_posted and (not rows[url].get("posted")
                                      or google_posted < rows[url]["posted"]):
                    rows[url]["posted"] = google_posted
                # Keep the earlier sighting.
                if r["first_seen"] and r["first_seen"] < rows[url]["first_seen"]:
                    rows[url]["first_seen"] = r["first_seen"]
            else:
                rows[url] = dict(
                    company=r["company"], title=posting_title(url, r["title"], r["company"]), url=url,
                    hard=r["hard"], soft=r["soft"], bucket=rules.canonical_bucket(r["bucket"]),
                    first_seen=r["first_seen"], sources={"google"},
                    pay=r.get("pay", ""), posted=r.get("posted", ""),
                    loc=r.get("loc", ""), home=bool(r.get("home") or r.get("latam")),
                    moved_from=r.get("moved_from", ""),
                    moved_on=r.get("moved_on", ""),
                    closed=r.get("closed", ""), closure_evidence=r.get('closure_evidence'), alt_url=r.get("alt_url", ""),
                    link_broken=r.get("link_broken", ""), source_section=r.get("source_section", ""))
                if r.get('source_section'):
                    rows[url]['sources'] = {'linkedin' if r['source_section'] in LINKEDIN_KEYS
                                            else r['source_section']}
    reviews = review_decisions.load()
    checks = HERE / "link-checks.json"
    if include_verification and checks.exists():
        for url, check in json.loads(checks.read_text()).items():
            row = rows.get(url)
            if (not row or row["closed"] or not check.get("date")
                    or check["date"] < row["first_seen"]
                    or (check["status"] != "closed"
                        and (datetime.date.today() - datetime.date.fromisoformat(check["date"])).days > 7)):
                continue
            if check["status"] == "closed":
                review = reviews.get(review_decisions.identity(url), {})
                if (review.get("access_status") == "live" and review.get("read_at")
                        and review["read_at"][:10] >= check["date"]):
                    continue
                row.update(bucket="closed", closed=check["date"],
                           closure_evidence=check.get("closure_evidence"))
            elif check["status"] == "live":
                link = check["link"]
                row.update(alt_url=link if link != url else "", link_broken="" if link else check["date"])
    active_sources = {}
    if dashboard or review_sources:
        for name, listings in private_sources().items():
            active_sources.update({url: (listing, listing.get('bucket') or name, name)
                                   for url, listing in listings.items()})
        if LINKEDIN:
            import linkedin_scan
            active_sources.update({url: (listing, listing['bucket'], 'linkedin')
                                   for url, listing in linkedin_scan.load().get('rows', {}).items()})
        for url, (listing, section, source) in active_sources.items():
            row = rows.setdefault(url, dict(listing, bucket='check', sources=set()))
            row['sources'].add(source)
            row['source_section'] = section
            row['first_seen'] = min(row['first_seen'] or listing['first_seen'], listing['first_seen'])
    pending = scan_agent_state.load()
    present = {scan_agent_state.identity(url) for url in rows}
    for key, item in pending.items():
        if key in present or not item.get('url'):
            continue
        saved = item.get('row') or {}
        rows[item['url']] = dict(company=saved.get('company', '?'),
            title=saved.get('title') or item['url'], url=item['url'],
            hard=saved.get('hard', []), soft=saved.get('soft', []),
            bucket=saved.get('bucket', 'failed'), first_seen=saved.get('first_seen') or
            datetime.date.today().isoformat(), sources=set(saved.get('sources') or ['google']), pay=saved.get('pay', ''),
            posted=saved.get('posted', ''), loc=saved.get('loc', ''),
            closed=saved.get('closed', ''), alt_url=saved.get('alt_url', ''), home=False,
            source_section=saved.get('source_section', ''))
    # A long-running board scan may save a snapshot loaded before a review.
    # Read the independent review store instead of trusting those older
    # derived reasons. Changed content/policy needs another glance, rather
    # than silently inheriting an obsolete positive recommendation.
    reviewed_rows = [(url, r, reviews.get(review_decisions.identity(url)) or {})
                     for url, r in rows.items()]
    positive = [(url, r, item) for url, r, item in reviewed_rows
                if item.get("luna_review_version") and item.get("bucket") in ("clean", "check", "level")
                and not r.get("closed")]
    if positive:
        cache = bodies.load()
        for url, r, item in positive:
            job = bodies.as_job(url, cache.get(url) or {})
            if not r["title"].strip() and job.get("title"):
                r["title"] = job["title"]
            r["title"] = posting_title(url, r["title"], r["company"], job.get("body"))
            if r["company"].strip() in ("", "?"):
                host = urlsplit(url).hostname or ""
                if host.endswith(".gupy.io"):
                    r["company"] = host.split(".")[0]
            same = (review_decisions.covers(item, job)
                    and item.get("geography_policy") == rules.GEOGRAPHY_POLICY)
            bucket = item["bucket"] if same else "check"
            reason = item.get("reason") or f"{REVIEW_NAME}"
            if not same:
                reason += f"; posting content or location policy changed; refresh {REVIEW_NAME}"
            r.update(bucket=bucket, hard=[], soft=[review_decisions.PREFIX+bucket, f"{AGENT_NAME}: "+reason])
    reported = {}
    history = {}
    for i in rule_reports.load() if reports is None else reports:
        history[job_identity(i["url"])] = i
        if i.get("open"):
            reported[job_identity(i["url"])] = i
    for url, r in rows.items():
        identity = job_identity(url)
        r["reported"] = identity in reported
        entry = reported.get(identity) or history.get(identity) or {}
        r["reported_note"] = entry.get("note", "")
        check = entry.get("last_check") or {}
        r["report_check_note"] = ((check.get("date", "") + ": " + check["note"].replace("Reviewed with Luna:", AGENT_NAME + ":"))
                                  if check.get("note") else "")
        # A row you have disputed is not clean. It waits under Reported until
        # the rule behind it is fixed, so it stops competing for attention.
        if r["reported"] and not r.get("closed"):
            r["bucket"] = "reported"
        m = mark_of(url)
        r["mark"] = m.get("verdict", "")
        r["state"] = m.get("state", "")
        r["note"] = shown_note(m)
        r["soft"] = [re.sub(r"^Luna:", AGENT_NAME + ":", text) for text in r["soft"]]
        if r["state"] == "luna_filtered":
            decision = reviews.get(review_decisions.identity(url)) or {}
            r["luna_filter_label"] = luna_filter_label(r["note"], decision, r.get("closed"))
        # A job you have dealt with leaves the live lists. Your own decision
        # outranks every rule, and a closed board listing.
        if feedback.is_handled(m):
            r["bucket"] = "luna_filtered" if m.get("state") == "luna_filtered" else "handled"
    reviews_file = HERE / "posting-reviews.json"
    if include_reviews and reviews_file.exists():
        for url, item in json.loads(reviews_file.read_text()).items():
            row = rows.get(url)
            if not row or row["bucket"] in ("handled", "luna_filtered", "closed", "reported"):
                continue
            if item.get("pending"):
                # Waiting is not a recommendation, so an excluded job stays in its own list.
                if row["bucket"] == "clean":
                    row["bucket"] = "check"
                row["soft"].append("Posting review pending")
            else:
                row.update(bucket=rules.canonical_bucket(item["bucket"]), hard=[], soft=[
                    item["reason"], "Posting: " + item["quote"]])
    # Pending/failed reviews annotate the existing category. Only a saved
    # review decision may reroute a job; waiting is not a recommendation.
    for r in rows.values():
        item = pending.get(scan_agent_state.identity(r['url']))
        if item and r['state'] not in ('applied', 'wont'):
            r.update(agent_pending=True, agent_pending_reason=item.get('reason', ''),
                     soft=r['soft'] + [f'{AGENT_NAME} check pending: '+item.get('reason', '')])
    # An application is to the opening, not one regional/reposted URL. Retain
    # explicit Won't marks; automatic exclusions must not resurrect an opening
    # already applied to. Another ad with the same title stays, with a warning.
    cache = bodies.load()
    by_job = {job_identity(r["url"]): r for r in rows.values()}
    set_openings(rows.values(), cache)
    applied_to = {by_job[job_identity(url)]["opening"] for url, mark in marks.items()
                  if mark["state"] == "applied" and job_identity(url) in by_job}
    applied_companies = {}
    for url, mark in marks.items():
        if mark["state"] != "applied":
            continue
        snapshot = mark.get("application") or {}
        row = by_job.get(job_identity(url)) or {}
        company = snapshot.get("company") or row.get("company", "")
        title = (snapshot.get("title") or (cache.get(url) or {}).get("title")
                 or row.get("title", ""))
        if not company:
            continue
        identity = role_identity({"company": company, "title": title})
        applied_companies.setdefault(identity[0], []).append({
            "url": url, "title": title or company,
            "date": snapshot.get("date") or mark.get("date", "")})
    for r in rows.values():
        r["ranked"] = r["bucket"] in ("clean", "check", "level")
        if r["opening"] in applied_to and r["state"] != "wont":
            r.update(state="applied", bucket="handled")
        elif (r["bucket"] in ("clean", "check", "level")
              and r["state"] not in ("applied", "wont")
              and role_identity(r)[0] in applied_companies):
            previous = max(applied_companies[role_identity(r)[0]], key=lambda a: a["date"])
            r.update(application_warning=previous)
            if r["bucket"] == "clean":
                r["bucket"] = "check"
            r["soft"].append(APPLIED_BEFORE)
    # A posting you passed on, put up again under a new link with the same text, is the
    # same decision. A link for another place has another location, so it stays open.
    passed = {by_job[job_identity(url)]["text"] for url, mark in marks.items()
              if mark["state"] == "wont" and job_identity(url) in by_job}
    for r in rows.values():
        if not r["state"] and r["text"] in passed:
            r.update(state="wont", bucket="handled")
    if not salary and not dashboard:
        return list(rows.values())
    rates = salary_rates.load()
    for row in rows.values():
        cached = cache.get(row['url']) or {}
        ranges = pay_ranges(cached.get('pay') or row.get('pay', ''),
                            cached.get('body', ''), json.dumps(cached.get('pay_ranges')))
        ranges = [value for value in ranges if value.get('scope', '').strip().casefold()
                  not in ('united states', 'us', 'usa', 'canada', 'united kingdom', 'uk')]
        row['salary'] = compensation.best(ranges, rates)
    if not dashboard:
        return list(rows.values())
    for r in rows.values():
        review = reviews.get(review_decisions.identity(r['url'])) or {}
        # Preserve source badges while grouping reviewed roles by priority.
        if (r['bucket'] in ('clean', 'check', 'level') and review.get('access_status') == 'live'
                and review.get('bucket') in ('clean', 'check', 'level') and not r.get('agent_pending')):
            r.pop('source_section', None)
            if review.get('reason', '').startswith(scan_agent_state.NO_FULL_POSTING):
                # Chrome opened the page and never got the posting. Only a person can tag it.
                r.update(agent_pending=True, agent_pending_reason=review['reason'].rstrip('.'))
                continue
            if r['bucket'] == 'check' and review.get('location_eligible') == 'unclear':
                job = cache.get(r['url']) or {}
                loc = next((place for place in (job.get('loc'), r.get('loc')) if places.names_place(place)),
                           r.get('loc') or job.get('loc') or '')
                away = rules.advertised_elsewhere(loc, r.get('title'), job.get('body'))
                if 'market' in review:
                    # The review read the page itself.
                    away, loc = bool(review['market']), review['market'] or loc
                r['bucket'] = 'other_market' if away else 'unclear'
                if away:
                    r['soft'] = [f'Advertised for {loc}. No broader hiring location confirmed.']
                elif review.get('reason', '').startswith('Exclusion lacked'):
                    r['soft'] = [f'Listed location: {loc or "unspecified"}. Check where the employer can hire.']
                r['note'] = '\n'.join(line for line in r['note'].splitlines()
                                       if not line.startswith(REVIEW_NAME + ' ('))
            continue
        if r.get('source_section') and r['bucket'] in ('clean', 'check', 'level', 'failed'):
            if not r.get('agent_pending') and review_decisions.identity(r['url']) not in reviews:
                r.update(agent_pending=True, agent_pending_reason=SOURCE_PENDING_REASON)
            r['bucket'] = r['source_section']
            continue
        if r['bucket'] not in ('clean', 'check', 'level'):
            continue
        if not review and ONSITE.search(r['title'] + ' ' + r['loc']):
            r['bucket'] = 'onsite'
            continue
        if (HOME_REMOTE_BUCKET and not r.get('closed') and rules.remote_signal(dict(cache.get(r['url']) or {}, title=r['title'], loc=r['loc']))
                and (rank.HOME.search(r['loc']) or rank.WORLDWIDE.search(r['loc']))):
            r['soft'].insert(0, r['loc'])
            r['bucket'] = HOME_REMOTE_BUCKET
    return one_per_posting([r for r in rows.values() if not r.get('source_section')
                            or r['url'] in active_sources or r.get('agent_pending')
                            or r['bucket'] in REJECTED])


def one_per_posting(rows):
    """Show a posting once when its sources spell the link differently."""
    found = {}
    for r in rows:
        found.setdefault(job_identity(r['url']), []).append(r)
    out = []
    for same in found.values():
        # A board can give an open job a new link. Its old link is closed and says nothing about the job.
        listed = [r for r in same if not r.get('closed') and r['bucket'] != 'failed']
        on_board = any('boards' in r['sources'] for r in listed)
        replaced = {r['url'] for r in same if r.get('closed') and listed and (on_board or 'boards' not in r['sources'])}
        same.sort(key=lambda r: (r.get('state') not in ('applied', 'wont'), r.get('state') == 'luna_filtered',
                                 r['url'] in replaced, r['bucket'] == 'failed', bool(r.get('agent_pending')),
                                 'boards' not in r['sources'], len(r['url'])))
        head = same[0]
        if len(same) > 1:
            head['sources'] = set().union(*(r['sources'] for r in same))
            head['first_seen'] = min((r['first_seen'] for r in same if r['first_seen']),
                                     default=head['first_seen'])
            head['variants'] = [r['url'] for r in same[1:]]
            for key in ('pay', 'salary'):
                head[key] = head.get(key) or next((r[key] for r in same if r.get(key)), head.get(key))
        out.append(head)
    return out


CSS = r"""
:root{
 --ink:#090d10;--ink-2:#0d1318;--panel:#11191f;--panel-2:#152027;
 --paper:#edf1eb;--muted:#849098;--faint:#58646c;--line:#243139;
 --acid:#b8f06a;--sky:#8ecbff;--amber:#f4bd67;--coral:#ff8f78;
 --violet:#c2a7ff;--shadow:0 24px 70px rgba(0,0,0,.28)
}
*{box-sizing:border-box}
html{color-scheme:dark;scroll-behavior:smooth}
body{margin:0;background:
 radial-gradient(900px 540px at 92% -10%,rgba(79,145,165,.16),transparent 62%),
 radial-gradient(760px 500px at -8% 18%,rgba(184,240,106,.07),transparent 65%),
 var(--ink);color:var(--paper);font:14px/1.45 "Avenir Next",Avenir,"Segoe UI",sans-serif;
 min-height:100vh}
body::before{content:"";position:fixed;inset:0;pointer-events:none;opacity:.035;
 background-image:url("data:image/svg+xml,%3Csvg viewBox='0 0 160 160' xmlns='http://www.w3.org/2000/svg'%3E%3Cfilter id='n'%3E%3CfeTurbulence type='fractalNoise' baseFrequency='.9' numOctaves='3' stitchTiles='stitch'/%3E%3C/filter%3E%3Crect width='100%25' height='100%25' filter='url(%23n)' opacity='.7'/%3E%3C/svg%3E")}
.page{width:min(1560px,calc(100% - 40px));margin:0 auto;padding:24px 0 64px}
.masthead{display:flex;justify-content:space-between;gap:24px;
 align-items:center;padding:20px 24px;border:1px solid var(--line);border-radius:16px;
 background:linear-gradient(145deg,rgba(20,31,38,.96),rgba(11,17,21,.96));box-shadow:var(--shadow);
 overflow:hidden;position:relative}
.eyebrow{color:var(--muted);font-size:11px;font-weight:600;letter-spacing:.08em;text-transform:uppercase;margin-bottom:6px}
.job-finished{color:var(--muted);font-size:12px;margin-top:10px}
.job-finished time{color:var(--paper);font-variant-numeric:tabular-nums}
h1{font:600 clamp(26px,3vw,36px)/1.1 "Iowan Old Style","Palatino Linotype",Georgia,serif;
 letter-spacing:-.045em;margin:0;max-width:780px}
.stats{display:flex;align-items:center;gap:24px;position:relative;z-index:1}
.stat{padding:0 0 0 20px;border-left:1px solid var(--line);min-width:110px}
.stat-value{display:block;font:600 27px/1 "Iowan Old Style",Georgia,serif;letter-spacing:-.03em}
.stat-label{display:block;color:var(--muted);font-size:10px;font-weight:700;letter-spacing:.13em;text-transform:uppercase;margin-top:8px}
.stat.hot .stat-value{color:var(--acid)}
.archive-link{font-size:13px;color:var(--sky);white-space:nowrap}
.bar{position:sticky;top:0;z-index:10;display:flex;align-items:center;gap:8px;margin:18px 0 12px;
 padding:10px;background:rgba(9,13,16,.82);border:1px solid rgba(36,49,57,.9);border-radius:14px;
 backdrop-filter:blur(18px);-webkit-backdrop-filter:blur(18px)}
.search{flex:1;min-width:160px;position:relative}
.search::before{content:"⌕";position:absolute;left:13px;top:7px;color:var(--faint);font-size:19px}
.search input{width:100%;height:38px;background:var(--panel);border:1px solid transparent;border-radius:9px;
 color:var(--paper);padding:0 13px 0 38px;font:inherit;outline:none;transition:.18s ease}
.search input:focus{border-color:#52636d;background:var(--panel-2);box-shadow:0 0 0 3px rgba(142,203,255,.08)}
.search input::placeholder{color:#68747b}
.bar button{height:38px;background:transparent;color:var(--muted);border:1px solid var(--line);border-radius:9px;
 padding:0 13px;font:600 11px/1 "Avenir Next",sans-serif;letter-spacing:.06em;text-transform:uppercase;cursor:pointer;transition:.18s ease}
.bar button:hover{color:var(--paper);border-color:#53626a;background:var(--panel)}
.results{display:grid;gap:12px}
.salary-source{display:block;color:var(--muted);margin-top:5px}
.salary-boards{padding:14px 20px;border-top:1px solid var(--line);font-size:12px}
details{--section:var(--sky);border:1px solid var(--line);border-radius:16px;background:rgba(13,19,24,.82);overflow:hidden}
details.clean{--section:var(--acid)} details.check{--section:var(--amber)}
details.country{--section:var(--sky)} details.blocked{--section:var(--coral)} details.onsite{--section:var(--coral)} details.failed{--section:var(--violet)}
details.reported{--section:var(--violet)}
details.closed{--section:#7c8a93} details.closed .role a{color:#9aa7ad}
summary{display:grid;grid-template-columns:34px minmax(150px,.7fr) minmax(220px,1.5fr) auto;gap:12px;
 align-items:center;list-style:none;cursor:pointer;user-select:none;padding:17px 20px;transition:background .18s ease}
summary::-webkit-details-marker{display:none} summary:hover{background:rgba(255,255,255,.018)}
.chev{display:grid;place-items:center;width:28px;height:28px;border:1px solid var(--line);border-radius:8px;color:var(--section);transition:transform .2s ease}
details[open] .chev{transform:rotate(90deg)}
.section-name{font:600 18px/1.1 "Iowan Old Style",Georgia,serif;letter-spacing:-.01em}
.section-note{color:var(--muted);font-size:12px}
.count{justify-self:end;color:var(--section);font-size:11px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;
 border:1px solid color-mix(in srgb,var(--section) 32%,transparent);border-radius:999px;padding:5px 9px}
.scroll{max-height:690px;overflow:auto;border-top:1px solid var(--line);background:rgba(7,11,14,.48)}
.scroll::-webkit-scrollbar{width:8px;height:8px}.scroll::-webkit-scrollbar-thumb{background:#35434b;border-radius:20px}.scroll::-webkit-scrollbar-track{background:transparent}
.job-head,.job{display:grid;grid-template-columns:minmax(86px,.65fr) minmax(250px,2.15fr) minmax(150px,1.15fr) minmax(100px,.7fr) 70px 82px 88px 118px;
 gap:16px;align-items:start;padding-left:20px;padding-right:20px}
.job-head{position:sticky;top:0;z-index:2;padding-top:9px;padding-bottom:8px;background:#10181d;color:var(--faint);
 font-size:9px;font-weight:700;letter-spacing:.14em;text-transform:uppercase;border-bottom:1px solid var(--line)}
.job-head button{justify-self:start;background:none;border:0;padding:2px 0;color:var(--muted);
 font:inherit;letter-spacing:inherit;text-transform:inherit;text-align:left;cursor:pointer}
.job-head button:hover,.job-head button:focus-visible,.job-head button[data-direction]{color:var(--paper)}
.job-head button::after{content:' ↕';white-space:nowrap}
.job-head button[data-direction="asc"]::after{content:' ↑'}
.job-head button[data-direction="desc"]::after{content:' ↓'}
.job{padding-top:13px;padding-bottom:13px;border-bottom:1px solid rgba(36,49,57,.72);position:relative;transition:background .16s ease}
.job:last-child{border-bottom:0}.job:hover{background:rgba(255,255,255,.025)}
.job.fresh{background:linear-gradient(90deg,rgba(184,240,106,.07),transparent 46%)}
.job.fresh::before{content:"";position:absolute;left:0;top:0;bottom:0;width:3px;background:var(--acid)}
.co{color:#a7b0b5;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:12px;font-weight:650;text-transform:lowercase;padding-top:2px}
.role a{color:#dfe9f0;text-decoration:none;font-size:14px;font-weight:600;letter-spacing:-.005em}
.role a:hover{color:var(--sky)}
.why{color:#c9a969;font-size:11px;line-height:1.4}.pay{color:#9fd58c;font-size:11px;line-height:1.4}
.posted,.seen{color:#738087;font-size:10px;white-space:nowrap;padding-top:3px;font-variant-numeric:tabular-nums}
.posted{color:#9aa7ad}
.empty{color:var(--muted);padding:24px 20px;font-family:"Iowan Old Style",Georgia,serif;font-style:italic}
.new,.mark,.dupe,.tag{display:inline-flex;align-items:center;border-radius:999px;font-size:9px;font-weight:750;line-height:1;
 letter-spacing:.06em;text-transform:uppercase;padding:4px 7px;vertical-align:2px;white-space:nowrap}
.new{background:var(--acid);color:#142006;margin-right:6px}.mark{margin-right:6px}
.mark.good{background:#276657;color:#d7fff2}.mark.bad{background:#713a3b;color:#ffe1dd}
.dupe{background:#293139;color:#bdc7cd;margin-left:7px}.also{display:block;color:var(--faint);font-size:10px;margin-top:5px}
.also a{color:#809dac;margin-right:7px;font-size:10px}.src{font-size:10px;white-space:nowrap;padding-top:1px}
.tag.g{background:#203b51;color:#abd8ff}.tag.b{background:#493b22;color:#f0cc85}.tag.both{background:#3c3054;color:#d8c3ff}
.health{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:1px;
 margin:14px 0 0;border:1px solid var(--line);border-radius:14px;overflow:hidden;background:var(--line)}
.health>*{background:rgba(13,19,24,.92);padding:13px 16px}
.health.bad{border-color:rgba(255,143,120,.45)}
.hcell{display:grid;gap:3px;border-left:2px solid transparent}
.hcell.ok{border-left-color:var(--acid)}.hcell.warn{border-left-color:var(--amber)}
.hcell.bad{border-left-color:var(--coral)}
.hlabel{color:var(--faint);font-size:9px;font-weight:700;letter-spacing:.14em;text-transform:uppercase}
.hwhen{font-size:14px;font-weight:600}
.hcell.warn .hwhen{color:var(--amber)}.hcell.bad .hwhen{color:var(--coral)}
.hnote{color:var(--muted);font-size:11px;font-variant-numeric:tabular-nums}
@media(max-width:720px){.health{grid-template-columns:1fr}}
.act{display:flex;flex-wrap:wrap;gap:4px;padding-top:1px}
.act button{background:transparent;color:var(--faint);border:1px solid var(--line);border-radius:7px;
 padding:4px 7px;font:700 9px/1 "Avenir Next",sans-serif;letter-spacing:.07em;text-transform:uppercase;
 cursor:pointer;transition:.15s ease;white-space:nowrap}
.act button:hover{color:var(--paper);border-color:#53626a;background:var(--panel)}
.act button.applied:hover{color:#a9f3c9;border-color:#2f7a5c}
.act button.wont:hover{color:#ffc0b4;border-color:#8a4a44}
.act button:disabled{opacity:.4;cursor:default}
.job.going{opacity:.25;transition:opacity .25s ease}
.mark.applied{background:#22614f;color:#c8fce8}.mark.wont{background:#5c4038;color:#ffd9cf}
.note{display:block;color:var(--faint);font-size:10px;font-style:italic;margin-top:4px}
.toast{position:fixed;left:50%;bottom:26px;transform:translate(-50%,14px);z-index:40;
 background:#11191f;border:1px solid var(--line);border-radius:10px;padding:10px 15px;
 font-size:12px;color:var(--paper);box-shadow:var(--shadow);opacity:0;pointer-events:none;
 transition:.22s ease}
.toast button{margin-left:8px;background:transparent;color:var(--sky);border:1px solid var(--line);border-radius:7px;
 padding:4px 8px;font:inherit;cursor:pointer}
.toast.show button{pointer-events:auto}
.toast.show{opacity:1;transform:translate(-50%,0)}
.toast.bad{border-color:rgba(255,143,120,.6);color:#ffc0b4}
.offline{margin:14px 0 0;padding:11px 15px;border:1px solid rgba(244,189,103,.45);border-radius:12px;
 background:rgba(244,189,103,.07);color:var(--amber);font-size:12px}
.act button.flag:hover{color:#d8c3ff;border-color:#6b5a93}
.act select.expect{background:var(--panel);color:var(--paper);border:1px solid #53626a;
 border-radius:7px;font:600 10px/1 "Avenir Next",sans-serif;padding:4px 5px;max-width:112px;cursor:pointer}
.mark.flagged{background:#3c3054;color:#d8c3ff}
.mark.reason{background:#26323a;color:#c4d5df}
.fb{grid-column:1/-1;display:grid;gap:7px;margin-top:11px;padding:12px;
 border:1px solid #5b4a7d;border-radius:11px;background:rgba(60,48,84,.22)}
.fb textarea{width:100%;background:var(--ink-2);color:var(--paper);border:1px solid var(--line);
 border-radius:8px;padding:9px 11px;font:13px/1.45 inherit;resize:vertical;outline:none}
.fb textarea:focus{border-color:#7a68a3;box-shadow:0 0 0 3px rgba(194,167,255,.09)}
.fb textarea::placeholder{color:#6d7880}
.fbrow{display:flex;align-items:center;gap:8px}
.fbhint{flex:1;color:var(--faint);font-size:10px;letter-spacing:.04em}
.fb button{height:29px;background:transparent;color:var(--muted);border:1px solid var(--line);
 border-radius:8px;padding:0 12px;font:700 10px/1 "Avenir Next",sans-serif;letter-spacing:.07em;
 text-transform:uppercase;cursor:pointer;transition:.15s ease}
.fb button.send{color:#d8c3ff;border-color:#6b5a93}
.fb button.send:hover{background:rgba(194,167,255,.12)}
.fb button.cancel:hover{color:var(--paper);border-color:#53626a}
.fb button:disabled{opacity:.45;cursor:default}
.note.said{color:#b9a7d9}
.note.moved{color:#9fb4c4}
.note.link{color:#f4bd67;font-style:normal}.note.link a{color:var(--sky)}
details.notqa{--section:#6f7a82} details.notqa .role a{color:#a2adb4}
details.level{--section:#8ecbff}
.chips{display:flex;flex-wrap:wrap;align-items:center;gap:6px;margin:0 0 12px;padding:0 2px}
.chips button{background:transparent;color:var(--muted);border:1px solid var(--line);border-radius:999px;
 padding:5px 11px;font:650 10px/1 "Avenir Next",sans-serif;letter-spacing:.06em;text-transform:uppercase;
 cursor:pointer;transition:.15s ease}
.chips button:hover{color:var(--paper);border-color:#53626a}
.chips button.on{background:var(--acid);color:#142006;border-color:var(--acid)}
.chipnote{color:var(--faint);font-size:11px;margin-left:4px}
.pts{display:inline-block;margin-left:6px;padding:1px 5px;border:1px solid var(--line);border-radius:6px;
 color:var(--muted);font-size:10px;font-weight:700;font-variant-numeric:tabular-nums}
.job:hover .pts{border-color:#53626a;color:var(--paper)}
@media(max-width:720px){.chips{gap:5px}.chips button{padding:5px 9px;font-size:9px}}
.jump{display:grid;grid-template-columns:34px minmax(150px,.7fr) minmax(220px,1.5fr) auto;gap:12px;
 align-items:center;padding:17px 20px;border:1px solid var(--line);border-radius:16px;
 background:rgba(13,19,24,.82);text-decoration:none;color:var(--paper);transition:.18s ease}
.jump:hover{background:rgba(255,255,255,.03);border-color:#53626a}
.jump .chev{color:var(--sky)}
.jump .count{justify-self:end;color:var(--sky);font-size:11px;font-weight:700;letter-spacing:.08em;
 text-transform:uppercase;border:1px solid color-mix(in srgb,var(--sky) 32%,transparent);
 border-radius:999px;padding:5px 9px}
@media(max-width:720px){.jump{grid-template-columns:30px 1fr auto;padding:15px}
 .jump .section-note{display:none}}
.hidden{display:none!important}
@keyframes rise{from{opacity:0;transform:translateY(8px)}to{opacity:1;transform:none}}
.masthead,.bar,.results>details{animation:rise .5s both}.bar{animation-delay:.06s}.results>details:nth-child(1){animation-delay:.1s}
.results>details:nth-child(2){animation-delay:.14s}.results>details:nth-child(3){animation-delay:.18s}
@media(max-width:1050px){.masthead{gap:18px}.stats{gap:18px}
 .job-head{display:flex;flex-wrap:wrap;gap:8px 16px}.job{grid-template-columns:110px minmax(240px,1.6fr) minmax(160px,1fr) 90px}.job .act{grid-row:2;grid-column:1}.job .src,.job .posted,.job .seen{grid-row:2}.job .src{grid-column:2}.job .posted{grid-column:3}.job .seen{grid-column:4}}
@media(max-width:720px){.page{width:min(100% - 22px,1560px);padding-top:12px}.masthead{padding:18px;align-items:flex-start;flex-direction:column;border-radius:15px}.stats{gap:16px;flex-wrap:wrap}.stat{padding-left:0;border-left:0;min-width:90px}
 .bar{flex-wrap:wrap}.search{flex-basis:100%}.bar button{flex:1}summary{grid-template-columns:30px 1fr auto;padding:15px}.section-note{display:none}
 .job{grid-template-columns:1fr;gap:7px;padding:15px 16px}.job .co,.job .role,.job .why,.job .pay,.job .src,.job .posted,.job .seen,.job .act{grid-column:1;grid-row:auto}.co{color:var(--muted)} }
@media(prefers-reduced-motion:reduce){*{scroll-behavior:auto!important;animation:none!important;transition:none!important}}
"""

_LINKEDIN_TITLES = {"linkedin_jobs": "LinkedIn Jobs", "linkedin_feed": "LinkedIn Feed"}
_FRONT = dict(EXTRA_SECTIONS)
for _key in LINKEDIN_KEYS:
    _FRONT.setdefault(_key, (_LINKEDIN_TITLES.get(_key, _key), ""))

SECTIONS = [(key, title, note) for key, (title, note) in _FRONT.items()] + [
    ("clean", "Strong matches", f"remote {config.ROLE_NOUN} with confirmed hiring scope"),
    ("check", "Worth a glance", "potential matches with open questions"),
    ("unclear", "Location unclear", "remote hiring eligibility needs confirmation"),
    ("level", "Backup opportunities", "lower seniority or lower priority"),
    ("notqa", f"Not a {config.ROLE_NOUN}", "the title does not match your role"),
    ("reported", "Reported", "checked daily; unresolved corrections stay here" if REPORTED_CHECK
     else "you said the bucket is wrong, waiting on a rules fix"),
    ("failed", "Could not read", "availability unconfirmed"),
    ("handled", "Handled", "applied, or you decided against it"),
    ("luna_filtered", f"Excluded by {AGENT_NAME}", f"reviewed by {AGENT_NAME}; findings saved in the review note"),
    ("other_market", "Other hiring locations", "advertised outside your search area · retained for review"),
    ("country", "Wrong country", "tied to a place you cannot work from"),
    ("onsite", "On-site / hybrid", "requires office attendance; not fully remote"),
    ("blocked", "Legally impossible", "US persons, clearance, US-only"),
    ("closed", "Archived", "the board stopped listing it"),
]
# Keep SECTIONS in the order they should be read, not the order they grew in.
_ORDER = ["clean", "check", "unclear", "level"] + list(_FRONT) + ["notqa", "reported", "failed",
                         "other_market", "country", "onsite", "blocked", "handled", "luna_filtered", "closed"]
SECTIONS = sorted(SECTIONS, key=lambda x: _ORDER.index(x[0]))

# Only what you have finished with leaves the main page: a posting the board
# took down, and one you have applied to or ruled out yourself. Everything else
# stays in front of you, because you tag these by hand and a row you cannot
# see is a row you cannot correct.
REJECTED = {"closed", "handled", "luna_filtered"}
MAIN = [x for x in SECTIONS if x[0] not in REJECTED]
ASIDE = [x for x in SECTIONS if x[0] in REJECTED]


def variant_label(r):
    """The word that tells one listing of a role apart from its twins."""
    for h in r["hard"] + r["soft"]:
        if h.startswith("board says country "):
            return h.rsplit(" ", 1)[1]
        if h.startswith(("location: ", "location unclear: ")):
            return h.split(": ", 1)[1][:22]
    return "listing"


def group_dupes(items):
    """One row per role. The same job posted per country is one role.

    Nothing is dropped: every other listing hangs off the row as a link.
    """
    groups = {}
    for r in items:
        groups.setdefault(role_key(r) if r.get("opening") else
                          (role_identity(r), r['url'] if set(r.get('sources', ())) - {'boards', 'google'} else ''), []).append(r)
    out = []
    for g in groups.values():
        g.sort(key=lambda x: (x.get("state") != "applied", bool(x.get("joined")), x["first_seen"]))
        head = dict(g[0])
        head["dupes"] = g[1:]
        seen = [x["first_seen"] for x in g if x["first_seen"]]
        if seen:
            head["first_seen"] = min(seen)
        posted = [x.get("posted", "") for x in g if x.get("posted")]
        if posted:
            head["posted"] = min(posted)
        out.append(head)
    return out


def one_section(rows):
    """Show an opening once, in the best of the sections that its links are in.

    A job like one you passed on, with another text or place, stays and says so.
    """
    order = {key: i for i, key in enumerate(source_buckets(rows) + [key for key, _, _ in SECTIONS])}
    viable = set(viable_buckets(rows))
    groups, passed = {}, {}
    for r in rows:
        if r["bucket"] not in REJECTED:
            groups.setdefault(role_key(r), []).append(r)
        elif r.get("state") == "wont":
            for key in {role_key(r), role_identity(r)}:
                passed.setdefault(key, r)
    moved = {}
    for key, same in groups.items():
        disputed = {r.get("loc", "") for r in same if r["bucket"] == "reported"}
        elsewhere = any(r.get("loc", "") not in disputed for r in same)
        choice = [r for r in same if (r["bucket"] == "reported") != elsewhere]
        # A link that waits for a review comes before one that is ruled out for another place.
        lead = min(choice, key=lambda r: (1 if r.get("agent_pending") else 0 if r["bucket"] in viable else 2,
                                          order.get(r["bucket"], len(order))))
        for r in same:
            old = passed.get(key) or passed.get(role_identity(r))
            new = {}
            if (r["bucket"], bool(r.get("agent_pending"))) != (lead["bucket"], bool(lead.get("agent_pending"))):
                new.update(bucket=lead["bucket"], agent_pending=lead.get("agent_pending"), joined=True)
            if old:
                new["passed_on"] = dict(url=old["url"], title=old["title"], loc=old.get("loc", ""))
            if new:
                moved[r["url"]] = dict(r, **new)
    return [moved.get(r["url"], r) for r in rows]


def viable_buckets(rows):
    return source_buckets(rows) + ["clean", "check", "unclear", "level"]


def viable_count(rows):
    """Count roles shown, rather than URL variants of one role."""
    return sum(len(group_dupes([r for r in rows if r["bucket"] == bucket and not is_jobgether(r)
                               and not r.get("agent_pending")]))
               for bucket in viable_buckets(rows))


def luna_filter_label(note, decision, closed):
    """Summarize the saved review, with the written note for older decisions."""
    labels = {"notqa": f"Not a {config.ROLE_NOUN}", "country": "Wrong country",
              "onsite": "On-site / hybrid", "blocked": "Legal restriction",
              "closed": "Closed"}
    bucket = decision.get("bucket")
    reason = decision.get("reason") or ""
    saved = re.search(r"(?i)^\w+ review \(\d{4}-\d{2}-\d{2}\) [—-] ([^:\n]+): ([^\n]*)", note, re.M)
    if saved:
        name, reason = saved.groups()
        bucket = next((key for key, label in labels.items() if label == name),
                      "blocked" if name == "Legally impossible" else bucket)
    if bucket == "notqa" and re.search(r"\bnon[- ]technical (?:role|position|work)\b", reason, re.I):
        return "Non-technical"
    if bucket == "country":
        for region, label in ((r"(?:U\.?S\.?A?\.?|United States)", "US only"),
                              (r"(?:Europe|EU|European Union)", "Europe only")):
            if re.search(rf"\b{region}[- ]only\b|\bonly (?:in |within )?(?:the )?{region}\b", reason, re.I):
                return label
    return labels.get(bucket, "Closed" if closed else "Reason unavailable")


def dupe_bits(r):
    """A count badge plus a link to every other listing of the same role."""
    d = r.get("dupes") or []
    if not d:
        return ""
    links = " ".join(
        f'<a href="{html.escape(x.get("alt_url") or x["url"])}" target="_blank">'
        f'{html.escape(variant_label(x))}</a>' for x in d)
    return (f'<span class="dupe">&times;{len(d) + 1}</span>'
            f'<span class="also">also: {links}</span>')


def src_tag(s):
    if s == {'linkedin'}:
        return '<span class="tag b">LinkedIn</span>'
    if len(s) == 1 and not s & {"boards", "google"}:
        return f'<span class="tag b">{html.escape(next(iter(s)).replace("_", " ").title())}</span>'
    if s == {"boards", "google"}:
        return '<span class="tag both">both</span>'
    if s == {"google"}:
        return '<span class="tag g">google</span>'
    return '<span class="tag b">boards</span>'



def actions(r):
    """The buttons on one row. They post to serve.py, which owns the writes."""
    u = html.escape(r["url"], quote=True)
    if feedback.is_handled(r):
        return f'<button data-mark="" data-url="{u}">reopen</button>'
    return (f'<button class="applied" data-mark="applied" data-url="{u}">applied</button>'
            f'<button class="wont" data-mark="wont" data-url="{u}">won\'t</button>'
            f'<button class="flag" data-flag="{u}">wrong</button>')


def feedback_box(r):
    """Include the classification shown when the user wrote the note."""
    u = html.escape(r["url"], quote=True)
    context = dict(company=r['company'][:80], title=r['title'][:200], bucket=r['bucket'],
                   reasons=[reason[:200] for reason in (r['hard'] + r['soft'])[:12]])
    encoded = html.escape(json.dumps(context), quote=True)
    return (f'<form class="fb hidden" data-url="{u}" data-context="{encoded}">'
            f'<textarea rows="2" placeholder="What is wrong with this one? '
            f'Plain words. I read these and change rules.py." '
            f'aria-label="what is wrong with this row"></textarea>'
            f'<div class="fbrow"><span class="fbhint">cmd + enter to send</span>'
            f'<button type="button" class="cancel">cancel</button>'
            f'<button type="submit" class="send">send</button></div></form>')


def render(rows, today, sections=None, aside=True, started=0):
    rows = one_section(rows)

    rows = [r for r in rows if not is_jobgether(r)]
    # A job that you reported waits for a rules fix, so it leaves this list too.
    waiting = [r for r in rows if r.get('agent_pending') and r['bucket'] != 'reported'
               and r.get('state') not in ('applied', 'wont')]
    waiting_urls = {r['url'] for r in waiting}
    if not aside:
        rows = [r for r in rows if r['url'] not in waiting_urls]
    mark_groups = {}
    for row in rows:
        mark_groups.setdefault(role_key(row), []).append(row['url'])
    def table(items):
        if not items:
            return '<div class="empty">none in this category</div>'
        items = group_dupes(items)
        # Best first. Bucketing says whether you can apply; this says which to
        # read first, and a 600-day-old evergreen posting is not it.
        items = sorted(items, key=lambda r: (bool(r.get('agent_pending') and r.get('hard')), rank.sort_key(r)))
        out = []
        for r in items:
            fresh = r["first_seen"] == today
            why = html.escape("; ".join(reason for reason in r["hard"] + r["soft"]
                if not reason.startswith(review_decisions.PREFIX)))
            if r.get("closed"):
                why = f'closed {r["closed"]}' + (f' &middot; {why}' if why else "")
            tag = '<span class="new">NEW</span>' if fresh else ""
            if r.get("mark") == "good":
                tag = '<span class="mark good">GOOD</span>' + tag
            elif r.get("mark") == "bad":
                tag = '<span class="mark bad">NO</span>' + tag
            if r.get("reported"):
                tag = '<span class="mark flagged">REPORTED</span>' + tag
            if r.get("state") == "applied":
                tag = '<span class="mark applied">APPLIED</span>' + tag
            elif r.get("state") == "wont":
                tag = '<span class="mark wont">WON\'T</span>' + tag
            elif r.get("state") == "luna_filtered" and not r.get('agent_pending'):
                label = html.escape(r.get("luna_filter_label") or "Reason unavailable")
                tag = (f'<span class="mark flagged">{html.escape(AGENT_NAME.upper())} FILTERED</span>'
                       f'<span class="mark reason">{label}</span>' + tag)
            if r.get('agent_pending'):
                tag = '<span class="mark flagged">REVIEW PENDING</span>' + tag
            when = "today" if fresh else r["first_seen"]
            note = (f'<span class="note">{html.escape(r["note"])}</span>'
                    if r.get("note") else "")
            if r.get('agent_pending'):
                note += (f'<span class="note said">Review pending: '
                         f'{html.escape(r.get("agent_pending_reason") or "full posting needs review")}.</span>')
            if r.get("application_warning"):
                previous = r["application_warning"]
                note += (f'<span class="note said">Check before applying: '
                         f'<a href="{html.escape(previous["url"], quote=True)}" '
                         f'target="_blank" rel="noopener">previous application</a> '
                         f'for {html.escape(previous["title"])} '
                         f'({html.escape(previous["date"] or "date unknown")}). '
                         'This opening may be different.</span>')
            if r.get("passed_on"):
                old = r["passed_on"]
                note += (f'<span class="note said">You said no to a similar opening: '
                         f'<a href="{html.escape(old["url"], quote=True)}" target="_blank" '
                         f'rel="noopener">{html.escape(old["title"])}</a>'
                         f'{html.escape(" · " + old["loc"] if old["loc"] else "")}. This one may be different.</span>')
            # The board publishes some postings on the company's own domain,
            # and that URL rots while the posting stays open. Say which link
            # to click rather than leaving you to find the dead one.
            if r.get("alt_url"):
                note += (f'<span class="note link">the board link is dead &middot; '
                         f'<a href="{html.escape(r["alt_url"])}" target="_blank" '
                         f'rel="noopener">open it here</a></span>')
            elif r.get("link_broken"):
                note += ('<span class="note link">the board lists this job, but the '
                         'verifier could not confirm a working link</span>')
            if r.get("moved_from"):
                was = dict((k, n) for k, n, _ in SECTIONS).get(
                    rules.canonical_bucket(r["moved_from"]), r["moved_from"])
                note += (f'<span class="note moved">was in {html.escape(was)} '
                         f'until {html.escape(r["moved_on"])}</span>')
            if r.get("reported_note"):
                note += (f'<span class="note said">reported: '
                         f'{html.escape(r["reported_note"])}</span>')
            if r.get("report_check_note"):
                note += (f'<span class="note said">'
                         f'{html.escape(r["report_check_note"])}</span>')
            # Not "why": that is the review note, and rank's reasons are the
            # ordering, which belongs in the score tooltip only.
            points, ranked = rank.score(r)
            age = rank.age_days(r)
            attrs = (f' data-score="{points}" data-age="{age if age is not None else -1}"'
                     f' data-pay="{1 if r.get("pay") else 0}"'
                     f' data-home="{1 if (r.get("home") or r.get("latam") or rank.HOME.search(r.get("loc") or "") or rules.IBERIA.search(r.get("loc") or "") or (rules.EUROPE_REGION.search(r.get("loc") or "") and r["bucket"] in ("clean", "check", "level"))) else 0}"'
                     f' data-src="{"both" if len(r["sources"]) == 2 else next(iter(r["sources"]))}"'
                     f' data-mark="{r.get("mark") or "none"}"')
            context = dict(company=r['company'], title=r['title'], state=r.get('state', ''),
                           urls=mark_groups[role_key(r)])
            attrs += (f' data-job-url="{html.escape(r["url"], quote=True)}"'
                      f' data-state="{html.escape(r.get("state", ""), quote=True)}"'
                      f' data-context="{html.escape(json.dumps(context), quote=True)}"')
            search = html.escape(" ".join([
                r["company"], r["title"], r.get("loc", ""), " ".join(r["hard"] + r["soft"]),
                r.get("pay") or "", r.get("posted") or "",
                r.get("state") or "", r.get("note") or "", r.get("luna_filter_label") or "",
                " ".join(sorted(r["sources"]))
            ]).lower(), quote=True)
            pay = html.escape(r.get('pay') or '—')
            salary = r.get('salary')
            attrs += (f' data-detected="{html.escape(r["first_seen"], quote=True)}"'
                      f' data-salary="{salary["annual_max"] if salary else ""}"')
            if salary:
                low, high = salary['annual_min'], salary['annual_max']
                amount = f'{low:,.0f}–{high:,.0f}' if low != high else f'{high:,.0f}'
                pay = f'US${amount}/year'
                if salary.get('conversion_date'):
                    original = f'{salary["currency"]} {salary["original_annual_min"]:,.0f}–{salary["original_annual_max"]:,.0f}/year'
                    pay = f'{html.escape(original)}<span class="salary-source">≈ US${amount}/year · FX {salary["conversion_date"]}</span>'
                if low <= compensation.THRESHOLD < high:
                    pay += f'<span class="salary-source">range crosses US${compensation.THRESHOLD:,}</span>'
                if salary.get('scope'):
                    pay += f'<span class="salary-source">{html.escape(salary["scope"])}</span>'
            out.append(
                f'<article class="job {"fresh" if fresh else ""}" data-search="{search}"{attrs}>'
                f'<div class="co">{html.escape(r["company"])}</div>'
                f'<div class="role">{tag}<a href="{html.escape(r.get("alt_url") or r["url"])}" '
                f'target="_blank" rel="noopener">{html.escape(r["title"] or r["url"])}</a>'
                f'{dupe_bits(r)}{note}</div><div class="why">{why or "-"}</div>'
                f'<div class="pay">{pay}</div>'
                f'<div class="src">{src_tag(r["sources"])}</div>'
                f'<div class="posted">{html.escape(r.get("posted") or "-")}</div>'
                f'<div class="seen">{when}<span class="pts" title="{html.escape("; ".join(ranked))}">{points}</span></div>'
                f'<div class="act">{actions(r)}</div>'
                f'{feedback_box(r)}</article>')
        columns = (("company", "Company"), ("role", "Role"), ("review", "Review note"),
                   ("salary", "Compensation"), ("source", "Source"), ("posted", "Posted"),
                   ("detected", "First detected"))
        head = '<div class="job-head">' + ''.join(
            f'<button type="button" data-sort="{key}">{label}</button>' for key, label in columns
        ) + '</div>'
        return f'<div class="scroll">{head}{"".join(out)}</div>'

    # Clean and Worth a glance open; the long lists start shut so they do not
    # bury the short ones. 1,144 wrong-country rows made the page unusable.
    OPEN = set(source_buckets(rows)) | {"level", "clean", "check", "unclear", "reported"}
    sections = sections or MAIN
    if aside:
        known = {key for key, _, _ in sections}
        sections = [(b, b.replace("_", " ").capitalize(), "from a private source")
                    for b in private_buckets(rows) if b not in known] + list(sections)
    parts = []
    high_urls = set()
    if aside:
        sections = [('awaiting', 'Awaiting review',
                     'unfinished checks · retained here until the full posting can be reviewed')] + sections
        paid = {role_key(row) for row in rows
                if compensation.qualifies(row) and row['url'] not in waiting_urls}
        high = [row for row in rows if role_key(row) in paid and row['url'] not in waiting_urls
                and row['bucket'] in ('clean', 'check', 'level') and not row.get('state')]
        high_urls = {row["url"] for row in high}
        parts.append(f'<details class="highsalary" open><summary><span class="chev">›</span>'
                     f'<span class="section-name">High salary ads</span><span>Above US${compensation.THRESHOLD:,}</span> '
                     f'<span class="count">{len(group_dupes(high))}</span></summary>{table(high)}'
                     '<a href="salary-boards.html">Salary-disclosing company boards</a></details>')
    side_links = ''.join(
        f'<a class="jump" href="{html.escape(url, quote=True)}" target="_blank" rel="noopener">'
        f'<span class="chev">›</span><span class="section-name">{html.escape(name)}</span>'
        f'<span class="section-note">{html.escape(note)}</span>'
        '<span class="count">Open →</span></a>' for name, note, url in SIDE_LINKS) if aside else ''
    linkedin = linkedin_scan.load() if LINKEDIN else {}
    for key, name, note in sections:
        if key == "clean":
            parts.append(side_links)
        if key in LINKEDIN_KEYS:
            status = linkedin.get('status', {}).get(key, SOURCE_NOT_CHECKED)
            note += ' · ' + html.escape(linkedin.get('date', '') + ' ' + status)
        items = waiting if key == 'awaiting' else [
            r for r in rows if r["bucket"] == key and r['url'] not in waiting_urls
            and r['url'] not in high_urls]
        grouped = group_dupes(items)
        n_new = len([r for r in grouped if r["first_seen"] == today])
        extra = f", {n_new} new" if n_new else ""
        op = " open" if key in OPEN else ""
        parts.append(
            f'<details id="{key}" class="{key}"{op}><summary>'
            f'<span class="chev">›</span><span class="section-name">{name}</span>'
            f'<span class="section-note">{note}</span>'
            f'<span class="count">{len(grouped)}{extra}</span>'
            f'</summary>{table(items)}'
            + '</details>')

    n_viable = viable_count(rows)
    n_new_viable = sum(sum(r["first_seen"] == today for r in group_dupes(
        [r for r in rows if r["bucket"] == key
         and not r.get("agent_pending")])) for key in viable_buckets(rows))
    shown = [r for r in rows if r["bucket"] in {k for k, _, _ in sections}]
    date_label = datetime.date.fromisoformat(today).strftime("%d %b %Y").upper()
    n_aside = len([r for r in rows if r["bucket"] in REJECTED and r['url'] not in waiting_urls])
    aside_counts = ", ".join(
        f'{len([r for r in rows if r["bucket"] == k and r["url"] not in waiting_urls]):,} {n.lower()}'
        for k, n, _ in ASIDE if any(r["bucket"] == k and r["url"] not in waiting_urls for r in rows))
    jump = (f'<a class="jump" href="report-rejected.html">'
            f'<span class="chev">\u203a</span>'
            f'<span class="section-name">Done with</span>'
            f'<span class="section-note">{aside_counts}</span>'
            f'<span class="count">{n_aside:,} on the next page</span></a>'
            if aside and n_aside else
            f'<a class="jump" href="report.html">'
            f'<span class="chev">\u2039</span>'
            f'<span class="section-name">Back to the shortlist</span>'
            f'<span class="section-note">everything still in play</span>'
            f'<span class="count">go back</span></a>')
    head_title = "Job shortlist" if aside else "Done with"
    header_stats = (
        f'<div class="stat"><span class="stat-value">{n_viable:,}</span><span class="stat-label">worth reviewing</span></div>'
        f'<div class="stat hot"><span class="stat-value">{n_new_viable:,}</span><span class="stat-label">new to review</span></div>'
        '<a class="archive-link" href="report-rejected.html">Done with →</a>'
        if aside else
        f'<div class="stat"><span class="stat-value">{sum(len(group_dupes([r for r in shown if r["bucket"] == key])) for key, _, _ in sections):,}</span><span class="stat-label">jobs</span></div>'
        '<a class="archive-link" href="report.html">← Back to shortlist</a>')
    script = r"""
<script>
const input=document.querySelector('#job-filter');
const store=window.sessionStorage;

// ---------- sort each table independently
const collation=new Intl.Collator(undefined,{numeric:true,sensitivity:'base'});
const sortValues={
 company:row=>row.querySelector('.co').textContent,
 role:row=>row.querySelector('.role > a').textContent,
 review:row=>row.querySelector('.why').textContent,
 salary:row=>row.dataset.salary,
 source:row=>row.querySelector('.src').textContent,
 posted:row=>row.querySelector('.posted').textContent,
 detected:row=>row.dataset.detected
};
document.querySelectorAll('.job-head').forEach(head=>{
 const buttons=[...head.querySelectorAll('button')];
 const table=head.parentElement;
 const key='sort:'+table.closest('details').className;
 function sort(button,direction){
  const column=button.dataset.sort;
  const entries=[...table.querySelectorAll('.job')].map(row=>{
   const value=sortValues[column](row).trim();
   return {row,value:value==='—'?'':value};
  });
  entries.sort((a,b)=>{
   if(!a.value||!b.value) return Number(!a.value)-Number(!b.value);
   const order=column==='salary'?Number(a.value)-Number(b.value):collation.compare(a.value,b.value);
   return direction==='asc'?order:-order;
  });
  table.append(...entries.map(entry=>entry.row));
  buttons.forEach(other=>{
   if(other!==button) delete other.dataset.direction;
   other.setAttribute('aria-label',other.textContent);
  });
  button.dataset.direction=direction;
  button.setAttribute('aria-label',button.textContent+', sorted '+(direction==='asc'?'ascending':'descending'));
 }
 buttons.forEach(button=>button.addEventListener('click',()=>{
  const column=button.dataset.sort;
  const direction=button.dataset.direction?(button.dataset.direction==='asc'?'desc':'asc'):
   (['salary','posted','detected'].includes(column)?'desc':'asc');
  sort(button,direction);
  try{store.setItem(key,column+':'+direction)}catch(e){}
 }));
 try{
  const [column,direction]=(store.getItem(key)||'').split(':');
  const button=buttons.find(item=>item.dataset.sort===column);
  if(button&&['asc','desc'].includes(direction)) sort(button,direction);
 }catch(e){}
});

// ---------- filter
const chips=[...document.querySelectorAll('.chips button')];
function chipOn(b){return b.classList.contains('on')}
function passes(row,q){
 if(row.classList.contains('going')) return false;
 if(q&&!row.dataset.search.includes(q)) return false;
 const ages=chips.filter(b=>b.dataset.chip==='age'&&chipOn(b)).map(b=>+b.dataset.max);
 if(ages.length){
  const a=+row.dataset.age;
  // Several day chips read as "or", so the widest one wins.
  if(a<0||a>Math.max(...ages)) return false;
 }
 if(chips.some(b=>b.dataset.chip==='home'&&chipOn(b))&&row.dataset.home!=='1') return false;
 if(chips.some(b=>b.dataset.chip==='pay'&&chipOn(b))&&row.dataset.pay!=='1') return false;
 const marks=chips.filter(b=>b.dataset.chip==='mark'&&chipOn(b)).map(b=>b.dataset.val);
 if(marks.length&&!marks.includes(row.dataset.mark)) return false;
 const srcs=chips.filter(b=>b.dataset.chip==='src'&&chipOn(b)).map(b=>b.dataset.val);
 if(srcs.length&&!srcs.some(v=>row.dataset.src===v||row.dataset.src==='both')) return false;
 return true;
}
function applyFilter(){
 const q=input.value.trim().toLowerCase();
 let shown=0,total=0;
 document.querySelectorAll('.job').forEach(row=>{
  total++;
  const ok=passes(row,q);
  row.classList.toggle('hidden',!ok);
  if(ok) shown++;
 });
 const filtering=q||chips.some(chipOn);
 document.getElementById('chipnote').textContent=filtering?shown+' of '+total+' shown':'';
 if(filtering) document.querySelectorAll('details').forEach(d=>{if(d.querySelector('.job:not(.hidden)'))d.open=true});
 try{
  store.setItem('filter',input.value);
  store.setItem('chips',JSON.stringify(chips.map(chipOn)));
 }catch(e){}
}
input.addEventListener('input',applyFilter);
chips.forEach(b=>b.addEventListener('click',()=>{b.classList.toggle('on');applyFilter()}));
document.addEventListener('keydown',e=>{
 if(e.key!=='/') return;
 const a=document.activeElement;
 if(a===input||a.tagName==='TEXTAREA'||a.tagName==='INPUT') return;
 e.preventDefault();input.focus();
});

// ---------- keep the view across a rebuild
function saveView(){
 try{
  store.setItem('open',JSON.stringify([...document.querySelectorAll('details')].map(d=>d.open)));
  store.setItem('scroll',String(window.scrollY));
 }catch(e){}
}
window.addEventListener('beforeunload',saveView);
(function restore(){
 try{
  const f=store.getItem('filter'); if(f) input.value=f;
  const on=JSON.parse(store.getItem('chips')||'null');
  if(on) chips.forEach((b,i)=>{if(on[i]) b.classList.add('on')});
  if(f||(on&&on.some(Boolean))) applyFilter();
  const open=JSON.parse(store.getItem('open')||'null');
  if(open) document.querySelectorAll('details').forEach((d,i)=>{if(i<open.length)d.open=open[i]});
  const y=store.getItem('scroll'); if(y) window.scrollTo(0,+y);
 }catch(e){}
})();

// ---------- writing needs serve.py
const live=location.protocol.startsWith('http');
const toast=document.createElement('div');toast.className='toast';document.body.appendChild(toast);
let toastTimer;
function say(msg,bad,undo){
 toast.textContent=msg;
 if(undo){
  const b=document.createElement('button');b.type='button';b.textContent='undo';
  b.addEventListener('click',undo);toast.append(' ',b);
 }
 toast.classList.toggle('bad',!!bad);toast.classList.add('show');
 clearTimeout(toastTimer);toastTimer=setTimeout(()=>toast.classList.remove('show'),undo?8000:2600);
}
if(!live){
 const w=document.createElement('div');w.className='offline';
 w.textContent='Opened as a file, so the buttons cannot save. Run python3 serve.py and open http://127.0.0.1:8777 instead.';
 document.querySelector('.bar').before(w);
}

// The section header count has to follow a row leaving, or the page lies.
function bumpCount(row,delta=-1){
 const d=row.closest('details'), c=d&&d.querySelector('.count');
 if(!c) return;
 c.textContent=c.textContent.replace(/^\d+/,n=>String(Math.max(0,+n+delta)));
}

let known=null;
let pendingWrites=0;
async function post(path,body){
 const controller=new AbortController();
 const timer=setTimeout(()=>controller.abort(),30000);
 const text=JSON.stringify(body);
 try{
  const r=await fetch(path,{method:'POST',headers:{'Content-Type':'application/json'},body:text,keepalive:path==='/mark'&&text.length<20000,signal:controller.signal});
  const d=await r.json().catch(()=>({}));
  if(!r.ok) throw Object.assign(new Error(d.error||('http '+r.status)),{refused:r.status>=400&&r.status<500});
  if(path==='/mark'&&d.saved!==true) throw new Error('Save was not confirmed');
  if(path==='/rule-report'&&d.item?.url!==body.url) throw new Error('Save was not confirmed');
  if(d.version) known=d.version;
  return d;
 }finally{clearTimeout(timer)}
}

// ---------- say what is wrong, in your own words
document.addEventListener('click',e=>{
 const f=e.target.closest('button[data-flag]');
 if(f){
  if(!live){say('Writes need serve.py. See the note above.',true);return}
  const box=f.closest('.job').querySelector('.fb');
  box.classList.remove('hidden'); box.querySelector('textarea').focus();
  return;
 }
 const c=e.target.closest('.fb button.cancel');
 if(c) c.closest('.fb').classList.add('hidden');
});

// A report waits in the browser like a mark, until the server has it.
const reports=new Map();
function keepReport(url,r){reports.set(url,r);try{localStorage.setItem('wrong:'+url,JSON.stringify(r))}catch(e){}}
function dropReport(url){reports.delete(url);try{localStorage.removeItem('wrong:'+url)}catch(e){}}
function reportedRow(url){return [...document.querySelectorAll('.job')].find(row=>row.dataset.jobUrl===url)}
function hideReported(url){
 const row=reportedRow(url);
 if(!row||row.classList.contains('going')||row.closest('details')?.id==='reported') return;
 row.classList.add('going','hidden');bumpCount(row);
}
let reporting=false,reportTimer,reportRounds=0;
async function sendReports(){
 if(reporting||!live||!reports.size) return;
 reporting=true;pendingWrites++;clearTimeout(reportTimer);
 try{
  for(const [url,r] of [...reports]){
   try{
    await post('/rule-report',{url,note:r.note,context:r.context,key:r.key});
    dropReport(url);say('Sent, and moved out of this list. Waiting on a rules fix.');
   }catch(err){
    if(!err.refused){keepReport(url,{...r,tries:(r.tries||0)+1});continue}
    dropReport(url);
    const row=reportedRow(url);
    if(row){
     row.classList.remove('going','hidden');bumpCount(row,1);applyFilter();
     const box=row.querySelector('.fb');box.classList.remove('hidden');box.querySelector('textarea').value=r.note;
    }
    say('Could not send it: '+err.message,true);
   }
  }
 }finally{reporting=false;pendingWrites--}
 showWaiting();
 if(reports.size) reportTimer=setTimeout(sendReports,Math.min(30000,2000*2**reportRounds++));
 else reportRounds=0;
}
function sendFeedback(form){
 const row=form.closest('.job');
 if(row.classList.contains('going')) return;
 const note=form.querySelector('textarea').value.trim();
 if(!note){say('Write what is wrong first.',true);return}
 const url=form.dataset.url;
 keepReport(url,{note,context:JSON.parse(form.dataset.context),key:Date.now()+'-'+Math.random()});
 form.classList.add('hidden');hideReported(url);
 say('Saving report…');
 sendReports();
}
document.addEventListener('submit',e=>{
 const form=e.target.closest('form.fb');
 if(!form) return;
 e.preventDefault(); sendFeedback(form);
});
document.addEventListener('keydown',e=>{
 if((e.metaKey||e.ctrlKey)&&e.key==='Enter'){
  const form=e.target.closest('form.fb');
  if(form){e.preventDefault();sendFeedback(form)}
 }
});

// ---------- marks
// A mark stays in the browser until a report that was built after the save is open.
// Only a refusal from the server puts a job back. No answer means: send it again.
const built=+document.body.dataset.built||0;
const marks=new Map();
const waiting=document.createElement('div');waiting.className='offline hidden';
document.querySelector('.bar').before(waiting);
function keepMark(url,m){marks.set(url,m);try{localStorage.setItem('mark:'+url,JSON.stringify(m))}catch(e){}}
function dropMark(url){marks.delete(url);try{localStorage.removeItem('mark:'+url)}catch(e){}}
function rowsOf(url){
 return [...document.querySelectorAll('.job')].filter(row=>
  row.dataset.jobUrl===url||(JSON.parse(row.dataset.context).urls||[]).includes(url));
}
function hideMarked(url,state){
 rowsOf(url).forEach(row=>{
  if(row.dataset.state===state||row.classList.contains('going')) return;
  row.classList.add('going','hidden');bumpCount(row);
 });
}
function restoreRows(url){
 rowsOf(url).forEach(row=>{
  if(!row.classList.contains('going')) return;
  row.classList.remove('going','hidden');bumpCount(row,1);
  row.querySelectorAll('button[data-mark]').forEach(b=>b.disabled=false);
 });
 applyFilter();
}
function showWaiting(){
 const n=[...marks.values(),...reports.values()].filter(m=>!m.saved&&m.tries).length;
 waiting.classList.toggle('hidden',!n);
 waiting.textContent=n?n+(n===1?' click is':' clicks are')+' not saved yet. This page sends '+(n===1?'it':'them')+' again until the server answers.':'';
}
let sending=false,retryTimer,failedRounds=0;
async function sendMarks(){
 if(sending||!live) return;
 sending=true;pendingWrites++;clearTimeout(retryTimer);
 const tried=new Set();
 try{
  let next;
  while(next=[...marks].find(([,m])=>!m.saved&&!tried.has(m.id))){
   const [url,m]=next,again=!!m.sent;tried.add(m.id);
   m.sent=true;keepMark(url,m);
   let answer,problem;
   try{answer=await post('/mark',{url,state:m.state,context:m.context,id:m.id,again,undo:m.undo,age:Math.max(0,Date.now()-(m.clicked||0))})}catch(err){problem=err}
   if(marks.get(url)?.id!==m.id) continue;
   if(answer){
    keepMark(url,{...m,saved:answer.at||Date.now()});
    say(m.undo?'Undone.':m.state?'Marked '+(m.state==='wont'?"won't apply":'applied')+', and moved to Handled.':'Reopened.',false,
     m.undo?null:()=>undoMark(url,m));
   }else if(problem.refused){
    dropMark(url);
    if(m.undo) hideMarked(url,m.context.state);else restoreRows(url);
    say(m.undo?problem.message:'Not saved. The job is back in the list. '+problem.message,true);
   }else keepMark(url,{...m,tries:(m.tries||0)+1});
   showWaiting();
  }
 }finally{sending=false;pendingWrites--}
 if([...marks.values()].some(m=>!m.saved)) retryTimer=setTimeout(sendMarks,Math.min(30000,2000*2**failedRounds++));
 else failedRounds=0;
}
function undoMark(url,m){
 keepMark(url,{state:m.context.state||'',context:{...m.context,state:m.state},undo:m.id,clicked:Date.now(),id:Date.now()+'-'+Math.random()});
 restoreRows(url);
 say('Undoing…');
 sendMarks();
}
document.addEventListener('click',e=>{
 const b=e.target.closest('button[data-mark]');
 if(!b) return;
 if(!live){say('Writes need serve.py. See the note above.',true);return}
 const row=b.closest('.job'), state=b.dataset.mark, url=b.dataset.url;
 if(row.classList.contains('going')) return;
 keepMark(url,{state,context:JSON.parse(row.dataset.context),clicked:Date.now(),id:Date.now()+'-'+Math.random()});
 hideMarked(url,state);
 say(state==='applied'?'Saving Applied…':state==='wont'?"Saving Won’t apply…":'Reopening…');
 sendMarks();
});
function takeMark(key,text){
 if(!key||!key.startsWith('mark:')) return;
 const url=key.slice(5);
 let m=null;
 try{m=JSON.parse(text)}catch(e){}
 if(!m){
  // Another tab dropped it: refused, or saved and shown by a newer report that this tab loads next.
  const old=marks.get(url);marks.delete(url);
  if(old&&!old.saved) restoreRows(url);
  return;
 }
 if(m.saved&&built>m.saved){dropMark(url);return}
 const old=marks.get(url);
 if(old&&old.state!==m.state) restoreRows(url);
 marks.set(url,m);hideMarked(url,m.state);
}
try{Object.keys(localStorage).forEach(key=>takeMark(key,localStorage.getItem(key)))}catch(e){}
window.addEventListener('pageshow',e=>{if(e.persisted) location.reload()});
window.addEventListener('storage',e=>{
 takeMark(e.key,e.newValue);showWaiting();
 const reopened=e.key?.startsWith('mark:')&&marks.get(e.key.slice(5));
 if(reopened?.saved&&!reopened.state&&!pendingWrites&&!rowsOf(e.key.slice(5)).length){saveView();location.reload();return}
 if(!sending&&[...marks.values()].some(m=>!m.saved)){clearTimeout(retryTimer);retryTimer=setTimeout(sendMarks,5000)}
});
sendMarks();
try{
 Object.keys(localStorage).filter(key=>key.startsWith('wrong:')).forEach(key=>{
  const url=key.slice(6);reports.set(url,JSON.parse(localStorage.getItem(key)));hideReported(url);
 });
}catch(e){}
sendReports();

// ---------- refresh when a scan finishes
if(live){
 setInterval(async()=>{
  if(pendingWrites) return;
  try{
   const v=(await (await fetch('/version',{cache:'no-store'})).json()).version;
   if(pendingWrites) return;
   if(known===null){known=v;return}
   if(v!==known){saveView();location.reload()}
  }catch(e){}
 },4000);
}
</script>"""
    home_title = (' title="' + html.escape(HOME_CHIP_TITLE, quote=True) + '"') if HOME_CHIP_TITLE else ""
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{head_title} · {date_label}</title><style>{CSS}</style></head>'
            f'<body data-built="{started // 10**6}">'
            f'<main class="page"><header class="masthead"><div>'
            f'<div class="eyebrow">{date_label}</div><h1>{head_title}</h1>'
            + job_finished_html() +
            f'</div><div class="stats">{header_stats}</div></header>'
            + health_html(today) +
            f'<nav class="bar"><label class="search"><input id="job-filter" type="search" '
            f'placeholder="Filter company, role, reason, salary…" autocomplete="off" aria-label="Filter jobs"></label>'
            f'<button onclick="document.querySelectorAll(\'details\').forEach(d=>d.open=true)">expand all</button>'
            f'<button onclick="document.querySelectorAll(\'details\').forEach(d=>d.open=false)">collapse all</button></nav>'
            f'<nav class="chips">'
            f'<button data-chip="age" data-max="7">posted 7 days</button>'
            f'<button data-chip="age" data-max="14">14 days</button>'
            f'<button data-chip="age" data-max="30">30 days</button>'
            f'<button data-chip="home"{home_title}>{html.escape(config.HOME_LABEL)}</button>'
            f'<button data-chip="pay">pay disclosed</button>'
            f'<button data-chip="mark" data-val="good">marked good</button>'
            f'<button data-chip="mark" data-val="none">unreviewed</button>'
            f'<button data-chip="src" data-val="google">from Google</button>'
            f'<button data-chip="src" data-val="boards">from boards</button>'
            f'<span class="chipnote" id="chipnote"></span></nav>'
            f'<section class="results">{"".join(parts)}{jump}</section>'
            f'</main>{script}</body></html>')


def salary_board_page():
    records = salary_boards.load()
    publishers = [(board, item) for board, item in records.items()
                  if item.get('ok') and item.get('with_salary')]
    failed = [(board, item) for board, item in records.items() if not item.get('ok')]
    parts = []
    for board, item in sorted(publishers, key=lambda pair: pair[0].split(':', 1)[1].casefold()):
        source, company = board.split(':', 1)
        example = (item.get('examples') or [{}])[0]
        link = (f'<a href="{html.escape(example["url"], quote=True)}" target="_blank" rel="noopener">'
                f'{html.escape(example.get("title", "View ad"))}</a>' if example.get('url') else '—')
        parts.append(f'<tr><td><a href="{html.escape(salary_boards.board_url(board), quote=True)}" '
                     f'target="_blank" rel="noopener">{html.escape(company)}</a><small>{html.escape(source)}</small></td>'
                     f'<td>{item["with_salary"]:,} / {item["jobs"]:,}</td><td>{link}</td>'
                     f'<td>{html.escape(item["checked_at"][:10])}</td></tr>')
    failures = ''.join(f'<li>{html.escape(board)}: {html.escape(item.get("error", "Unavailable"))}</li>'
                       for board, item in sorted(failed))
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>Salary-disclosing company boards</title><style>{CSS}'
            'table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:14px;border-bottom:1px solid var(--line)}'
            'th,small{color:var(--muted);font-size:12px}small{display:block;margin-top:5px}'
            '.intro{color:var(--muted);line-height:1.6;margin:20px 0}.board-search{width:100%;padding:14px;'
            'background:var(--panel);border:1px solid var(--line);color:var(--paper);border-radius:10px;margin:10px 0}'
            '</style></head><body><main class="page"><a href="report.html">← Back to shortlist</a>'
            '<header class="masthead" style="margin-top:20px"><div><div class="eyebrow">Published compensation</div>'
            '<h1>Salary-disclosing company boards</h1></div>'
            f'<div class="stats"><div class="stat"><span class="stat-value">{len(publishers):,}</span>'
            '<span class="stat-label">boards with salary ads</span></div></div></header>'
            '<p class="intro">A company appears here when at least one current ad publishes a salary amount or range. '
            'Disclosure can vary by role, location and currency. This inventory covers all roles on each board; '
            'the High salary ads section keeps the shortlist’s role, location and application-history filters. '
            'Its threshold uses the maximum of a published annual salary range, compared in USD. Other currencies '
            'use dated <a href="https://frankfurter.dev/" target="_blank" rel="noopener">reference exchange rates</a>; '
            'the original amount and conversion date stay visible. Regional pay bands can differ. Equity and on-target earnings '
            'do not count as base salary; unclear currencies and hourly rates are not compared with the annual threshold.</p>'
            f'<p class="intro">{sum(bool(i.get("ok")) for i in records.values()):,} boards answered; '
            f'{len(failed):,} could not be checked. A failed check does not mean a company omits salary.</p>'
            '<input class="board-search" aria-label="Filter salary-disclosing boards" placeholder="Filter company or role…" '
            'oninput="const q=this.value.toLowerCase();document.querySelectorAll(\'tbody tr\').forEach(r=>r.hidden=!r.textContent.toLowerCase().includes(q))">'
            '<div class="scroll"><table><thead><tr><th>Company / board</th><th>Ads with salary / all ads</th>'
            '<th>Example salary ad</th><th>Checked</th></tr></thead><tbody>' + ''.join(parts) + '</tbody></table></div>'
            + (f'<details style="margin-top:20px"><summary>Unavailable boards ({len(failed)})</summary><ul>{failures}</ul></details>' if failed else '')
            + '</main></body></html>')


def open_reports(reports):
    return {job_identity(item["url"]): item.get("note", "") for item in reports if item.get("open")}


def current_rows(built, marks, reports):
    """The rows of the last build with what you clicked since then. Only the clicked jobs change."""
    rows, states = list(built["rows"]), built["states"]
    changed = {url for url in marks.keys() | states.keys()
               if (marks.get(url) or {}).get("state", "") != states.get(url, "")}
    reported = open_reports(reports)
    jobs = {job_identity(url) for url in changed} | (reported.keys() ^ built["reports"].keys())
    remarks = {job_identity(url) for url, mark in marks.items()
               if (mark["verdict"], mark["note"]) != built["remarks"].get(url, ("", ""))}
    if not jobs and not remarks:
        return rows
    mark_of = marks_finder(marks)
    row_of = {job_identity(r["url"]): r for r in rows}

    def role_of(url):
        """The role you applied to, as it was then. Else the role as it is now."""
        saved = (marks.get(url) or {}).get("application") or built["applications"].get(url) or {}
        row = row_of.get(job_identity(url)) or {}
        company = saved.get("company") or row.get("company", "")
        return company and role_identity(dict(company=company, title=saved.get("title") or row.get("title", "")))
    applied, past, passed = set(), {}, set()
    for url, mark in marks.items():
        role, row = role_of(url), row_of.get(job_identity(url))
        if mark["state"] == "wont" and row:
            passed.add(row["text"])
        if mark["state"] == "applied" and row:
            applied.add(row["opening"])
        if mark["state"] == "applied" and role:
            application = mark.get("application") or {}
            past.setdefault(role[0], []).append({
                "url": url, "title": application.get("title") or application.get("company", ""),
                "date": application.get("date") or mark.get("date", "")})
    roles = {role_of(url) for url in changed} | {role_identity(row_of[job]) for job in jobs if job in row_of}
    roles.discard("")
    openings = {row_of[job]["opening"] for job in jobs if job in row_of}
    companies = {role[0] for role in roles}

    def moved(r):
        job, role = job_identity(r["url"]), role_identity(r)
        if job in jobs or r["opening"] in openings:
            state = mark_of(r["url"]).get("state", "")
            if state != "wont" and r["opening"] in applied:
                state = "applied"
            if not state and r["text"] in passed:
                state = "wont"
            if state != r["state"] or (job in reported) != r["reported"]:
                back = feedback.is_handled(r) or r["reported"] or r.get("application_warning")
                r = dict(built["before"].get(job) or dict(r, bucket="check") if back else r)
                r.update(state=state, reported=job in reported)
                if state in ("applied", "wont"):
                    r.update(bucket="handled", agent_pending=False)
                elif state:
                    r["bucket"] = "luna_filtered"
                elif job in reported and not r.get("closed"):
                    r.update(bucket="reported", reported_note=reported[job])
        if role[0] in companies and r["state"] not in ("applied", "wont") and not r["reported"]:
            new = max(past.get(role[0], []), key=lambda a: a["date"], default=None)
            if r.get("application_warning"):
                r = dict(built["before"].get(job) or r, state=r["state"], application_warning=None)
            if new and r["ranked"]:
                r = dict(r, application_warning=new,
                         soft=[s for s in r["soft"] if s != APPLIED_BEFORE] + [APPLIED_BEFORE])
                if r["bucket"] == "clean":
                    r["bucket"] = "check"
        if job in remarks:
            mark = mark_of(r["url"])
            r = dict(r, mark=mark.get("verdict", ""), note=shown_note(mark))
        return r

    return [moved(r) for r in rows]


@contextlib.contextmanager
def one_build():
    """One build at a time in all processes. A slow one must not put its older page over a newer one."""
    with OUT.with_name(".report.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def main():
    with one_build():
        build()


def build():
    started = time.time_ns()
    marks, reports = feedback.read(), rule_reports.load()
    rows = [r for r in load(dashboard=True, marks=marks, reports=reports) if not is_jobgether(r)]
    # What a job looks like without your mark, so that Reopen needs no new build.
    away = {job_identity(r["url"]) for r in rows
            if feedback.is_handled(r) or r["reported"] or r.get("application_warning")}
    unmarked = {url: dict(mark, state="") for url, mark in marks.items()}
    before = {job_identity(r["url"]): r for r in load(dashboard=True, marks=unmarked, reports=[])
              if job_identity(r["url"]) in away}
    today = str(datetime.date.today())
    main_page = render(rows, today, MAIN, aside=True, started=started)
    archive_page = render(rows, today, ASIDE, aside=False, started=started)
    extra = [(b, b.replace("_", " ").capitalize(), "") for b in private_buckets(rows)]
    runlog.record("report", ok=True, rows=len(rows),
                  viable=viable_count(rows))
    storage.write_bytes(ROWS, pickle.dumps(dict(
        rows=rows, before=before, applications={url: mark["application"] for url, mark in marks.items()
                                                if mark.get("application")},
        states={url: mark["state"] for url, mark in marks.items()},
        remarks={url: (mark["verdict"], mark["note"]) for url, mark in marks.items()},
        reports=open_reports(reports))))
    storage.write_text(OUT, main_page)
    storage.write_text(OUT_NO, archive_page)
    storage.write_text(OUT_SALARY, salary_board_page())
    for key, name, _ in extra + SECTIONS:
        items = [r for r in rows if r["bucket"] == key]
        grouped = group_dupes(items)
        new = len([r for r in grouped if r["first_seen"] == today])
        print(f"  {name}: {len(grouped)}" + (f" ({new} new)" if new else ""))
    print(OUT)


if __name__ == "__main__":
    main()
