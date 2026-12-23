"""Keep a ledger of the Chrome sessions a scan starts and the tabs they open.

A session closes its own tab when it ends. A session that is stopped or killed
cannot. sweep() closes the tabs of every dead session, so no stop leaves a tab.

  chrome_tabs.py --sweep      close the tabs of sessions that are gone
  chrome_tabs.py --stop-all   stop every session, then close every recorded tab
  chrome_tabs.py --check      say if this process may control Chrome tabs
"""
import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from urllib.parse import urlsplit

import storage

APP = 'Google Chrome'
# A session asked to finish must close its tab and exit within this many seconds.
SESSION_GRACE = 40
# An entry this old is for a tab nobody can check any more.
STALE = 7 * 86400
LIST = '''on run
  if application "%s" is not running then return ""
  set out to ""
  set gap to character id 9
  tell application "%s"
    repeat with w in windows
      repeat with t in tabs of w
        set out to out & (id of t) & gap & (URL of t) & linefeed
      end repeat
    end repeat
  end tell
  return out
end run''' % (APP, APP)
CLOSE = '''on run wanted
  if application "%s" is not running then return ""
  set out to ""
  tell application "%s"
    repeat with one in wanted
      set n to one as integer
      repeat with w in windows
        set found to (tabs of w whose id is n)
        if (count of found) > 0 then
          close item 1 of found
          set out to out & (one as text) & linefeed
        end if
      end repeat
    end repeat
  end tell
  return out
end run''' % (APP, APP)


def ledger():
    me = Path(os.environ.get('JOBKIT_ME') or Path(__file__).resolve().parent.parent / 'me')
    return me / 'scan' / 'chrome-tabs.json'


def _edit(change):
    """Read the ledger, apply change(data) and save it, all under one lock."""
    path = ledger()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.with_suffix('.lock').open('a+') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                data = json.loads(path.read_text())
            except (OSError, ValueError):
                data = {}
            data = {'sessions': data.get('sessions') or {}, 'tabs': data.get('tabs') or {}}
            before = json.dumps(data, sort_keys=True)
            result = change(data)
            if json.dumps(data, sort_keys=True) != before:
                storage.write_json(path, data, indent=1)
            return result
    except OSError as error:
        # A stop or a page read must never fail because the ledger cannot be used.
        print(f'tab ledger not usable: {error}', file=sys.stderr, flush=True)
        return change({'sessions': {}, 'tabs': {}})


def load():
    if not ledger().exists():
        return {'sessions': {}, 'tabs': {}}
    return _edit(lambda data: json.loads(json.dumps(data)))


def _ps(pid, field):
    try:
        return subprocess.run(['/bin/ps', '-o', field + '=', '-p', str(int(pid))], capture_output=True,
                              text=True, timeout=5, env=dict(os.environ, LC_ALL='C')).stdout.strip()
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        return None


def born(pid):
    """When the process started. With the pid it names one process, also after the pid is used again."""
    return _ps(pid, 'lstart') or ''


def alive(pid, started=''):
    """A process that ended but was not collected by its parent is not alive.

    With started, a different process that now has the same pid is not alive either.
    """
    try:
        os.kill(int(pid), 0)
    except (ProcessLookupError, ValueError, TypeError):
        return False
    except PermissionError:
        pass
    state = _ps(pid, 'stat')
    if state is None:
        return True
    if not state or state.startswith('Z'):
        return False
    now = born(pid) if started else ''
    return not now or now == started


def live(pid, entry):
    return alive(pid, (entry or {}).get('born', ''))


def host(url):
    try:
        return (urlsplit(url or '').hostname or '').lower()
    except ValueError:
        return ''


def chrome_pid():
    try:
        found = subprocess.run(['/usr/bin/pgrep', '-x', APP], capture_output=True, text=True, timeout=5)
        return int(found.stdout.split()[0])
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None


def add_session(pump, directory, scratch):
    _edit(lambda data: data['sessions'].update(
        {str(pump): dict(directory=str(directory), scratch=str(scratch), started=time.time(),
                         born=born(pump))}))


def drop_session(pump):
    _edit(lambda data: data['sessions'].pop(str(pump), None))


class Tabs:
    """The tabs one Chrome session used. The relay of that session owns them."""

    def __init__(self):
        self.hosts = {}
        self.chrome = None
        self.born = born(os.getpid())

    def note(self, tab, *urls):
        seen = self.hosts.setdefault(int(tab), set())
        new = {host(url) for url in urls} - seen - {''}
        if not new and seen:
            return
        seen.update(new)
        self.chrome = self.chrome or chrome_pid()
        entry = dict(owner=os.getpid(), born=self.born, hosts=sorted(seen), chrome=self.chrome,
                     seen=time.time())
        _edit(lambda data: data['tabs'].update({str(int(tab)): entry}))

    def forget(self, tab):
        self.hosts.pop(int(tab), None)
        _edit(lambda data: data['tabs'].pop(str(int(tab)), None))

    def close_left(self):
        return sweep(owner=os.getpid()) if self.hosts else {}


def run_script(script, *arguments):
    """Return the script output, or None when this process may not control Chrome."""
    try:
        result = subprocess.run(['/usr/bin/osascript', '-e', script, *map(str, arguments)],
                                capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


def open_tabs():
    """Return {tab id: url} for every open tab, or None when Chrome cannot be asked."""
    listing = run_script(LIST)
    if listing is None:
        return None
    tabs = {}
    for line in listing.splitlines():
        number, _, url = line.partition('\t')
        if number.strip().isdigit():
            tabs[int(number)] = url.strip()
    return tabs


def close_tabs(tabs):
    closed = run_script(CLOSE, *tabs) if tabs else ''
    return {int(line) for line in (closed or '').split() if line.isdigit()}


def ask_to_finish(pumps, reason):
    """Tell the sessions of these pump processes to close their tab and end."""
    wanted = {str(pump) for pump in pumps}
    asked = []
    for pump, session in load()['sessions'].items():
        if pump not in wanted or not live(pump, session):
            continue
        try:
            storage.write_text(Path(session['directory']) / 'stopped', reason)
            asked.append(int(pump))
        except OSError:
            pass
    return asked


def wait_gone(pids, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline and any(alive(pid) for pid in pids):
        time.sleep(0.25)
    return not any(alive(pid) for pid in pids)


def sweep(everything=False, owner=None):
    """Close the recorded tabs of dead sessions. Never touch a tab that is not in the ledger."""
    if not ledger().exists():
        return {}
    data = load()
    for pump, session in data['sessions'].items():
        if not live(pump, session):
            shutil.rmtree(session.get('scratch') or '', ignore_errors=True)
            drop_session(pump)
    chosen = {tab: entry for tab, entry in data['tabs'].items()
              if (entry.get('owner') == owner if owner
                  else everything or not live(entry.get('owner'), entry))}
    if not chosen:
        return {}
    now_open = open_tabs()
    report = {'closed': [], 'gone': [], 'left': []}
    if now_open is None:
        done = [tab for tab, entry in chosen.items() if time.time() - entry.get('seen', 0) > STALE]
        report['left'] = sorted(set(chosen) - set(done))
        report['note'] = f'This process may not control {APP}. Run: scan/daily-agent.sh --check tabs'
    else:
        chrome = chrome_pid()
        wanted = []
        for tab, entry in chosen.items():
            url = now_open.get(int(tab))
            if url is None or entry.get('chrome') not in (None, chrome):
                report['gone'].append(tab)
            elif host(url) in entry.get('hosts', []):
                wanted.append(int(tab))
            else:
                # The tab moved to a page the session never opened. It is the user's now.
                report['gone'].append(tab)
        closed = close_tabs(wanted)
        report['closed'] = sorted(str(tab) for tab in closed)
        report['left'] = sorted(str(tab) for tab in set(wanted) - closed)
        done = report['closed'] + report['gone']
    _edit(lambda saved: [saved['tabs'].pop(tab, None) for tab in done])
    return report


def stop_all(grace=SESSION_GRACE):
    """Stop every recorded session, then close every recorded tab."""
    from run_limited import terminate_tree
    pumps = [int(pump) for pump, session in load()['sessions'].items() if live(pump, session)]
    reports = [terminate_tree(pump, grace=1, session_grace=grace) for pump in pumps]
    reports.append(sweep(everything=True))
    if not pumps and not any(reports):
        return {}
    return {'sessions': len(pumps), **{key: sorted(tab for report in reports for tab in report.get(key, []))
                                       for key in ('closed', 'left')}}


def check():
    tabs = open_tabs()
    if tabs is None:
        return (f'This process may not control {APP}. Allow it in System Settings, '
                'Privacy & Security, Automation. Until then a killed session leaves its tab open.')
    return ''


def main(arguments):
    if arguments == ['--check']:
        problem = check()
        print(problem or f'{APP} tab control works')
        return int(bool(problem))
    if arguments == ['--sweep']:
        report = sweep()
    elif arguments == ['--stop-all']:
        report = stop_all()
    else:
        sys.exit(__doc__)
    if report:
        print(time.strftime('%F %T'), 'tab sweep', json.dumps(report))
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
