#!/usr/bin/env python3
"""Your own verdicts on a job. The one store the report writes to.

feedback.json started as url -> "good" | "bad". It now holds three separate
things per job, because they answer different questions:

  verdict  good | bad | ""        was this worth showing me
  state    applied | wont | luna_filtered | ""    have I dealt with it
  note     free text              why

The old one-word shape is still read, so nothing marked before this file
existed is lost. It is rewritten in the new shape on the next write.

No network, no rendering. mark.py, report.py and serve.py all come through
here so the shape is defined once.
"""
import fcntl, json, pathlib, datetime, os, tempfile, time
from contextlib import contextmanager

import config

F = config.STATE / "feedback.json"

VERDICTS = ("good", "bad", "")
# "wont" is short for "will not apply". "luna_filtered" archives a reviewed
# job without claiming a manual rejection. All three hide the job from the live lists.
STATES = ("applied", "wont", "luna_filtered", "")
HANDLED = ("applied", "wont", "luna_filtered")


def _entry(v):
    """One stored value, in the new shape, whichever shape it was saved in."""
    if isinstance(v, str):
        return {"verdict": v, "state": "", "note": "", "date": ""}
    entry = {"verdict": v.get("verdict", ""), "state": v.get("state", ""),
             "note": v.get("note", ""), "date": v.get("date", "")}
    if isinstance(v.get("at"), int):
        entry["at"] = v["at"]
    if isinstance(v.get("application"), dict):
        entry["application"] = v["application"].copy()
    return entry


def load():
    """url -> entry. Missing or unreadable file reads as empty, never raises."""
    try:
        return read()
    except OSError:
        return {}


def now():
    return time.time_ns() // 10**6


def read():
    """The saved marks. A file that cannot be read now raises: a save must not start from an empty store."""
    try:
        return {u: _entry(v) for u, v in json.loads(F.read_text()).items()}
    except FileNotFoundError:
        return {}
    except (ValueError, AttributeError):
        return {}


@contextmanager
def locked():
    with F.with_name(".feedback.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def save(marks):
    """Write the whole store atomically, so a crash cannot truncate it.

    load() reads a damaged file as empty, so that file is set aside, never overwritten.
    """
    try:
        json.loads(F.read_text()).items()
    except FileNotFoundError:
        pass
    except (ValueError, AttributeError):
        kept = F.with_name(f"feedback-damaged-{datetime.datetime.now():%Y%m%d-%H%M%S}.json")
        os.replace(F, kept)
        print(f"  {F.name} could not be read. Its old content is in {kept.name}", flush=True)
    fd, tmp = tempfile.mkstemp(dir=str(F.parent), prefix=".feedback-")
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(marks, fh, indent=1)
        os.replace(tmp, F)
    except BaseException:
        pathlib.Path(tmp).unlink(missing_ok=True)
        raise


def set_fields(url, *, row=None, by_review=False, at=None, **fields):
    """Change only the named fields of one job. Returns the stored entry.

    With by_review, a job that you marked in the meantime keeps your mark.
    `at` is the time of your click in milliseconds, now by default.

    Reads the live file first, so a click in the browser cannot overwrite a
    mark made from the terminal a second earlier.
    """
    for k, v in fields.items():
        if k == "verdict" and v not in VERDICTS:
            raise ValueError(f"verdict must be one of {VERDICTS}")
        if k == "state" and v not in STATES:
            raise ValueError(f"state must be one of {STATES}")

    def unsaved(entry):
        return fields.get("state") == "applied" and (
            entry["state"] != "applied" or not entry.get("application"))

    # The report load is slow, so it runs before the lock is taken.
    if not row and unsaved(load().get(url) or _entry({})):
        import report
        row = report.row_for(url)
    with locked():
        marks = read()
        entry = marks.get(url) or _entry({})
        if by_review and entry["state"] in ("applied", "wont"):
            return entry
        if unsaved(entry) and row:
            import bodies
            title = row["title"]
            if not title or title.strip().casefold() == row["company"].strip().casefold():
                title = (bodies.load().get(url) or {}).get("title") or title
            entry["application"] = {
                "company": row["company"], "title": title,
                "date": (entry["date"] if entry["state"] == "applied" else "")
                        or str(datetime.date.today())}
        entry.update({k: v for k, v in fields.items()
                      if k in ("verdict", "state", "note")})
        # The newest decision on a link counts. A rating or a note alone is no decision, so it keeps the old day.
        if "state" in fields or by_review:
            entry["date"] = str(datetime.date.today())
        if "state" in fields and not by_review:
            entry["at"] = at or now()
        marks[url] = entry
        save(marks)
    return entry


def put_back(changed):
    """Undo a click: {link: (entry before, entry after)}. Returns the links that got their mark back.

    A link with a newer decision stays. A newer note stays too.
    """
    done = set()
    with locked():
        marks = read()
        for url, (before, after) in changed.items():
            entry = marks.get(url) or {}
            if (entry.get("state"), entry.get("at")) != (after["state"], after.get("at")):
                continue
            back = dict(before or _entry({}), at=now())
            back.update({k: entry[k] for k in ("verdict", "note") if entry[k] != after[k]})
            marks[url] = back
            done.add(url)
        save(marks)
    return done


def is_handled(entry):
    return bool(entry) and entry.get("state") in HANDLED
