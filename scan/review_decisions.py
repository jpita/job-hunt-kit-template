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
    item = store.get(identity(url))
    new = sorted(set(scan_prints) - prints(item)) if item else []
    if not new:
        return False
    item["scan_fingerprints"] = [*(item.get("scan_fingerprints") or ()), *new][-KEPT:]
    storage.write_json(F, store, indent=1)
    return True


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
