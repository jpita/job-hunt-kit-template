"""Reviews you authorised, valid only for the reviewed job content. Passive: no key turns it on."""
import hashlib
import json
import re

import config
import rules
import storage

F = config.STATE / "review-decisions.json"
PREFIX = "reviewed classification: "
BUCKETS = {"clean", "check", "level", "country", "blocked", "notqa", "onsite"}
KEPT = 6
EXCLUSIONS = {"country", "blocked", "notqa", "onsite"}
# Shorter text proves nothing: any page holds a few common words.
READ_BEFORE_CHARS = 200
EVIDENCE_CHARS = 40


def identity(url):
    match = re.match(r"https://(?:job-)?boards(?:\.eu)?\.greenhouse\.io/([^/]+)/jobs/(\d+)(?:[/?#]|$)",
                     url or "", re.I)
    return f"greenhouse:{match[1].lower()}:{match[2]}" if match else url


def fingerprint(job):
    fields = {}
    for name in ("title", "loc", "country", "body"):
        value = job.get(name) or ""
        if name == "body":
            value = rules.strip(value)
        fields[name] = re.sub(r"\s+", " ", value).strip()
    fields["remote"] = job.get("remote")
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


def load():
    try:
        value = json.loads(F.read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def prints(item):
    """The text a review stands for: as the reviewer read it, and as the scans save it."""
    item = item or {}
    return {value for value in (item.get("fingerprint"), *(item.get("scan_fingerprints") or ())) if value}


def covers(item, job):
    return fingerprint(job) in prints(item)


def accept(url, scan_prints):
    """Record scan text that was saved while the posting still read as it did in the review."""
    store = load()
    if not record(store, identity(url), scan_prints):
        return False
    storage.write_json(F, store, indent=1)
    return True


def squash(text):
    """Letters and digits only, so spacing, case and punctuation do not count as a change."""
    return re.sub(r"[\W_]+", "", rules.strip(text or "")).casefold()


def whole(job):
    return squash(" ".join(str(job.get(name) or "") for name in ("title", "loc", "country", "body")))


def read_before(new, old):
    """The new text holds nothing the old text did not: it sits whole inside it.

    A board gives the description alone, and the posting page wraps the same description
    in its own buttons and headings. An added or changed line breaks the match.
    """
    body, page = squash(new.get("body")), whole(old)
    return (len(body) >= READ_BEFORE_CHARS and body in page
            and all(squash(new.get(name)) in page for name in ("title", "loc")))


def evidence_stands(item, job):
    """A saved exclusion holds while every line it quoted is still in the posting.

    A review saved before scan texts were recorded has no scan text to compare with. Its
    first scan text is taken as read on the same proof, whatever the result of the review.
    """
    item = item or {}
    quotes = [squash(quote) for quote in item.get("evidence") or ()]
    text = whole(job)
    return ((item.get("bucket") in EXCLUSIONS or "scan_fingerprints" not in item)
            and item.get("bucket") in BUCKETS and sum(map(len, quotes)) >= EVIDENCE_CHARS
            and all(quote and quote in text for quote in quotes))


def record(store, key, new):
    item = store.get(key)
    new = sorted(set(new) - prints(item)) if item else []
    if new:
        item["scan_fingerprints"] = [*(item.get("scan_fingerprints") or ()), *new][-KEPT:]
    return bool(new)


def page_was_read(item):
    """The review read the posting page in Chrome. Reviews saved before the flag name their reader only."""
    return bool(item.get("location_page_checked") or "Chrome" in (item.get("reader") or ""))


def carry(replaced):
    """Keep a review when a scan saves a text that the review has read in full.

    replaced: (url, the text saved before, the text saved now).
    """
    store = load()
    kept = [url for url, old, new in replaced
            if covers(store.get(identity(url)), old) and read_before(new, old)
            and record(store, identity(url), [fingerprint(new)])]
    if kept:
        storage.write_json(F, store, indent=1)
    return kept


def match(job):
    url = job.get("url")
    if not url:
        return None
    item = load().get(identity(url)) or {}
    item = {**item, "bucket": rules.canonical_bucket(item.get("bucket"))}
    if "soft" in item:
        item["soft"] = [PREFIX + rules.canonical_bucket(reason[len(PREFIX):])
                        if reason.startswith(PREFIX) else reason
                        for reason in item["soft"]]
    if item.get("bucket") in BUCKETS and covers(item, job):
        if (item["bucket"] == "country"
                and item.get("geography_policy") != rules.GEOGRAPHY_POLICY
                and rules.new_european_scope(job)):
            hard, _ = rules.geo_verdict(job.get("loc"), job.get("country"),
                job.get("body"), job.get("title") or "", remote=rules.remote_signal(job))
            if not hard:
                return None
        return item
    return None
