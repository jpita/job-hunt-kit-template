#!/usr/bin/env python3
"""Check the login of the Claude CLI before the Chrome steps of the daily run.

The Chrome steps start Claude sessions. With no login, each of them fails.
This records one `login` run that says so, and warns some days before the login ends.

  python3 claude_login.py     record the state, exit 1 when Claude is not logged in
"""
import datetime
import json
import os
import subprocess
import sys

import runlog

# A login that ends within this many days is shown as a warning.
WARN_DAYS = 3
NOT_LOGGED_IN = 'Claude is not logged in. Run `claude auth login` in a terminal.'


def state(now=None, run=subprocess.run):
    """(logged in, text, days left). Logged in is None when the CLI gives no answer."""
    command = [os.environ.get('CLAUDE_BIN', 'claude'), 'auth', 'status']
    try:
        answer = json.loads(run(command, capture_output=True, text=True, timeout=30).stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None, 'The Claude CLI gave no login state.', None
    if not isinstance(answer, dict) or 'loggedIn' not in answer:
        return None, 'The Claude CLI gave no login state.', None
    if not answer['loggedIn']:
        return False, NOT_LOGGED_IN, None
    try:
        ends = datetime.datetime.fromisoformat(str(answer['loginExpiresAt']).replace('Z', '+00:00'))
    except (KeyError, ValueError):
        return True, '', None
    now = now or datetime.datetime.now(datetime.timezone.utc)
    left = ends - now
    if left.total_seconds() <= 0:
        return False, NOT_LOGGED_IN, 0
    day = ends.astimezone().strftime('%d %b %Y')
    if left.days < WARN_DAYS:
        return True, f'The Claude login ends on {day}. Run `claude auth login` before that day.', left.days
    return True, f'The Claude login ends on {day}.', left.days


def main():
    logged_in, text, days = state()
    print(text or 'Claude is logged in.', flush=True)
    if logged_in is None:
        return 0
    runlog.record('login', ok=logged_in, why=text, **({} if days is None else {'days_left': days}))
    return 0 if logged_in else 1


if __name__ == '__main__':
    sys.exit(main())
