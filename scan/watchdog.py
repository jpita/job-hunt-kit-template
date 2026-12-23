#!/usr/bin/env python3
"""A few hours after the daily scan, warn with a Mac notification if it did not finish clean.

launchd runs it (see install-launchd.sh). Rerun the scan by hand with: scan/daily-agent.sh
"""
from datetime import datetime
import json
from zoneinfo import ZoneInfo

import chrome_tabs
import config
import notify
import runlog

ZONE = ZoneInfo(config.TIMEZONE or "UTC")


def main():
    today = datetime.now(ZONE).date()
    lock = config.STATE / ".daily.lock"
    try:
        pid = (lock / "pid").read_text().strip()
        started = (lock / "started").read_text().strip() if (lock / "started").exists() else ""
    except OSError:
        pid = ""
    if pid and chrome_tabs.alive(pid, started):
        notify.notify("Job scan still running", "Started today and not finished yet.")
        return
    try:
        runs = json.loads(runlog.F.read_text()) if runlog.F.exists() else []
    except (OSError, ValueError) as error:
        notify.notify("Job scan warning", f"runs.json unreadable: {error}")
        return
    daily = [r for r in runs if r.get("kind") == "daily"
             and datetime.fromisoformat(r["when"]).astimezone(ZONE).date() == today]
    if not daily:
        notify.notify("Job scan did not run today", "Run scan/daily-agent.sh when you can.")
    elif not daily[-1].get("ok"):
        failed = notify.failures()
        notify.notify("Job scan finished with errors",
                      "; ".join(failed)[:200] or daily[-1].get("why") or "see runs.json")


if __name__ == "__main__":
    main()
