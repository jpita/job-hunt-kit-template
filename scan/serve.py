#!/usr/bin/env python3
"""Serve the report so clicking in it can write to disk.

A page opened as file:// cannot save anything, so the checkboxes would live
only in the browser and report.py would never see them. This serves the same
report over http from 127.0.0.1 and accepts the writes.

It also rebuilds the page when a scan finishes, and the page polls /version so
an open tab refreshes itself.

  python3 serve.py            http://127.0.0.1:<PORT from me/search.py>
  python3 serve.py --port N

By default it binds 127.0.0.1 and refuses a request whose Host header is not
local, so another site cannot reach it. Set SERVE_HOST = "0.0.0.0" and
SERVE_EXTRA_HOSTS in me/search.py to reach it from a phone on your Wi-Fi.

A launchd agent keeps it running. It starts itself again when one of its code
files or me/search.py changes. To start it again by hand:

  launchctl kickstart -k gui/$(id -u)/com.$(whoami).job-scan-server
"""
import argparse, datetime, json, os, pathlib, pickle, subprocess, sys, threading, time, traceback, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import config
import marks
import report
import rule_reports
import runlog

HERE = config.STATE
CODE = pathlib.Path(__file__).resolve().parent
PAGE = HERE / "report.html"
ASIDE = HERE / "report-rejected.html"
SALARY = HERE / "salary-boards.html"
ROWS = HERE / "report-rows.pickle"
# Any of these changing means the page is out of date. Your clicks are not here: page() puts them on it.
WATCH = [HERE / n for n in (
    "work/linkedin/results.json", "board-seen.json", "google-seen.json",
    "runs.json", "agent-check-pending.json",
    "link-checks.json", "posting-reviews.json",
    "salary-boards.json", "salary-rates.json")] + [
    CODE / n for n in (
        "report.py", "rules.py", "judge.py", "rank.py", "marks.py", "posting_url.py",
        "scan_agent_state.py", "salary_boards.py",
        "compensation.py", "salary_rates.py")] + [config.FILE]
SERVE_HOST = getattr(config.S, "SERVE_HOST", "127.0.0.1")
EXTRA_HOSTS = tuple(h.lower() for h in getattr(config.S, "SERVE_EXTRA_HOSTS", ()))
ALLOWED_HOSTS = ("127.0.0.1", "localhost", "[::1]", *EXTRA_HOSTS)


def watched():
    """Every file whose change makes the page stale, private sources included."""
    return WATCH + sorted((HERE / "sources").glob("*.json"))


_build_lock = threading.Lock()
_last_build = 0.0
REBUILD_INTERVAL = 30
MAX_URL = 2000
# A click carries every link of its role.
MAX_BODY = 1 << 20
_mark_lock = threading.Lock()
_refresh_lock = threading.Lock()
_refresh_timer = None


def other_spellings(url, saved):
    """Marks on other spellings of one link, which would hide a reopened job again."""
    job = report.job_identity(url)
    return [u for u, item in saved.items()
            if u != url and marks.is_handled(item) and report.job_identity(u) == job]


def set_mark(url, *, context=None, at=None, **fields):
    """Apply, pass on or reopen a grouped role while retaining individual notes."""
    with _mark_lock:
        state = fields.get('state')
        if state not in ('applied', 'wont', ''):
            return marks.set_fields(url, **fields)
        at = at or marks.now()
        saved = marks.load()
        job = report.job_identity(url)
        newer = [item for u, item in saved.items() if item.get('at', 0) > at and item['state'] != state
                 and report.job_identity(u) == job]
        if newer:
            return newer[0]
        row = context if isinstance(context, dict) else None
        variants = []
        if row is None:
            # Compatibility for older pages: raw metadata only, no report processing.
            catalog = json.loads(report.BOARD.read_text()) if report.BOARD.exists() else {}
            for item in json.loads(report.GOOGLE.read_text()) if report.GOOGLE.exists() else []:
                catalog.setdefault(item['url'], item)
            row = next((item for u, item in catalog.items()
                        if report.job_identity(u) == report.job_identity(url)), None)
            if row:
                variants = [u for u, item in catalog.items()
                            if report.role_identity(item) == report.role_identity(row)]
        if not row or not all(isinstance(row.get(k), str) and row[k].strip()
                              for k in ('company', 'title')):
            if state == 'applied' and not (row and all(isinstance(row.get(k), str) for k in ('company', 'title'))):
                raise ValueError('Refresh the page and try marking Applied again')
            entry = marks.set_fields(url, row=row, at=at, **fields)
            if state == '':
                for other in other_spellings(url, saved):
                    marks.set_fields(other, at=at, state=state)
            return entry
        variants = row.get('urls', variants)
        if not isinstance(variants, list) or any(not isinstance(u, str) or len(u) > MAX_URL
                or not u.startswith(('https://', 'http://')) for u in variants):
            raise ValueError('Invalid grouped job links')
        identities = {report.job_identity(u) for u in [url, *variants]}
        applied = {u for u, item in saved.items()
                   if item['state'] == 'applied' and report.job_identity(u) in identities}
        targets = {url}
        if state in ('applied', 'wont'):
            protected = {report.job_identity(u) for u, item in saved.items()
                         if item['state'] in ('applied', 'wont')}
            targets.update(u for u in variants if report.job_identity(u) not in protected)
        elif saved.get(url, {}).get('state') != 'wont' and row.get('state') != 'wont':
            targets.update(applied)
        else:
            targets.update(u for u, item in saved.items()
                           if item['state'] == 'wont' and report.job_identity(u) in identities)
        if state == '':
            targets.update(other_spellings(url, saved))
        entry = marks.set_fields(url, row=row, at=at, **fields)
        for other in sorted(u for u in targets - {url} if saved.get(u, {}).get('at', 0) <= at):
            marks.set_fields(other, row=row, at=at, state=state)
        return entry


_undo, _started = {}, {}
_undo_lock = threading.Lock()


def mark_with_undo(url, key, *, again=False, **fields):
    """Save a click and keep what it changed, so that undo gives back exactly that.

    `again` is a click that the page sent before. After a restart it can find its own mark.
    """
    if not key:
        return set_mark(url, **fields)
    with _undo_lock:
        if key in _undo:
            return None
        # A click that failed halfway is sent again. Undo goes back to before its first try.
        lost = again and key not in _started
        before, times = _started.setdefault(key, (marks.read(), set()))
        fields["at"] = fields.get("at") or marks.now()
        times.add(fields["at"])
        set_mark(url, **fields)
        if lost and (before.get(url) or {}).get("state", "") == fields.get("state", ""):
            _undo[key] = url, {}
        else:
            _undo[key] = url, {u: (before.get(u), item) for u, item in marks.read().items()
                               if item.get("at") in times and item != before.get(u)}
        for store in (_undo, _started):
            while len(store) > (200 if store is _undo else 20):
                store.pop(next(iter(store)))
        _started.pop(key, None)


def undo_mark(key):
    with _undo_lock:
        url, changed = _undo.get(key) or (None, {})
        if changed is None:
            return
        if not changed:
            raise ValueError("This click is too old to undo. Reopen the job on the Done with page.")
        with _mark_lock:
            if url not in marks.put_back(changed):
                raise ValueError("This job changed again after the click. Reopen it on the Done with page.")
        _undo[key] = url, None


def schedule_rebuild():
    """One more build for all inputs that change in the meantime."""
    global _refresh_timer
    with _refresh_lock:
        if _refresh_timer:
            _refresh_timer.cancel()
        _refresh_timer = threading.Timer(REBUILD_INTERVAL, lambda: build_if_stale(force=True))
        _refresh_timer.daemon = True
        _refresh_timer.start()


def version():
    """Refresh clients only when a completed page is available."""
    build_if_stale()
    return page_version()


STARTED = time.time_ns()
CODE_CHECK_SECONDS = 5
# A file that changed less than this long ago can be one of many that an edit or a checkout still writes.
CODE_SETTLE_SECONDS = 2
_code_refused = set()


def loaded_code():
    """The files of this program that this process holds in memory, and the settings file."""
    files = {pathlib.Path(module.__file__).resolve() for module in list(sys.modules.values())
             if getattr(module, "__file__", None)}
    return sorted({f for f in files if f.parent == CODE} | {pathlib.Path(config.FILE).resolve()})


def changed_code(since=None):
    since = STARTED if since is None else since
    return [f for f in loaded_code() if f.exists() and f.stat().st_mtime_ns > since]


def restart_on_new_code(now=None):
    """Start the server again when its code changed. A process keeps the code that it imported."""
    changed = changed_code()
    if not changed:
        return False
    now = time.time_ns() if now is None else now
    if max(f.stat().st_mtime_ns for f in changed) > now - CODE_SETTLE_SECONDS * 10**9:
        return False
    for file in changed:
        try:
            compile(file.read_text(), str(file), "exec")
        except (SyntaxError, ValueError, OSError) as error:
            key = (file, file.stat().st_mtime_ns if file.exists() else 0)
            if key not in _code_refused:
                _code_refused.add(key)
                print(f"{datetime.datetime.now():%H:%M:%S} {file.name} changed and does not compile, "
                      f"no restart: {error}", flush=True)
            return False
    args = list(getattr(sys, "orig_argv", None) or [sys.executable, *sys.argv])
    if "--no-open" not in args:
        args.append("--no-open")
    # No mark and no report is half written when the process is replaced.
    with _build_lock, _mark_lock:
        print(f"{datetime.datetime.now():%H:%M:%S} code changed ({', '.join(f.name for f in changed)}). "
              f"Starting again.", flush=True)
        os.execv(sys.executable, [sys.executable, *args[1:]])
    return True


def watch_code():
    while True:
        time.sleep(CODE_CHECK_SECONDS)
        try:
            restart_on_new_code()
        except Exception:
            traceback.print_exc()


def inputs_version():
    """The state of everything the page is built from. A build records its own run, so those records are left out."""
    files = [f.stat().st_mtime_ns if f.exists() else 0 for f in watched() if f.name != runlog.F.name]
    return files, [run for run in runlog.load() if run.get("kind") != "report"][-1:]


def page_version():
    return "-".join(str(f.stat().st_mtime_ns if f.exists() else 0)
                    for f in (PAGE, ASIDE, SALARY))


def build_report():
    """Build in another process. Threads share one processor, so a click would wait for the build."""
    subprocess.run([sys.executable, str(CODE / "report.py")], check=True)


def build_if_stale(which=None, *, force=False):
    """Serve completed pages while refreshing stale data in the background."""
    global _last_build
    which = which or PAGE
    if not which.exists():
        with _build_lock:
            if not which.exists():
                build_report()
                _last_build = time.monotonic()
        return which.read_bytes()
    if not _build_lock.acquire(blocking=False):
        return which.read_bytes()
    try:
        newest = max(f.stat().st_mtime_ns for f in watched() if f.exists())
        stale = [f for f in (PAGE, ASIDE, SALARY, ROWS)
                 if not f.exists() or f.stat().st_mtime_ns < newest]
        refresh = force or (stale and time.monotonic() - _last_build >= REBUILD_INTERVAL)
    except BaseException:
        _build_lock.release()
        raise
    if not refresh:
        _build_lock.release()
        return which.read_bytes()

    def rebuild():
        global _last_build
        before = inputs_version()
        try:
            build_report()
        except Exception:
            traceback.print_exc()
        finally:
            _last_build = time.monotonic()
            _build_lock.release()
            # The page that was just built does not have what was saved during the build.
            # A scan saves many times, so the next build waits.
            if inputs_version() != before:
                schedule_rebuild()

    threading.Thread(target=rebuild, daemon=True).start()
    return which.read_bytes()


_page_lock = threading.Lock()
_pages = {}


def page(which):
    """The page of the last build with every saved mark on it."""
    static = build_if_stale(which)
    if which == SALARY or not ROWS.exists():
        return static
    # The state of the files is read before the files: a later save gives a new page.
    key = [f.stat().st_mtime_ns if f.exists() else 0 for f in (ROWS, marks.F, rule_reports.F, runlog.F)]
    key.append(int(time.time() // 60))
    with _page_lock:
        if _pages.get(which, (None,))[0] != key:
            started = time.time_ns()
            try:
                rows = report.current_rows(pickle.loads(ROWS.read_bytes()), marks.read(), rule_reports.load())
                text = report.render(rows, str(datetime.date.today()), report.MAIN if which == PAGE else report.ASIDE,
                                     aside=which == PAGE, started=started)
            except Exception:
                # The browser still hides what you marked after this older page was built.
                traceback.print_exc()
                return static
            _pages[which] = key, text.encode()
        return _pages[which][1]


class Handler(BaseHTTPRequestHandler):
    server_version = "job-scan"

    def log_message(self, fmt, *a):
        # One line per write, nothing for the version polling. launchd captures
        # stdout through a pipe, so an unflushed line is invisible for hours.
        if self.command == "POST":
            print(f"{datetime.datetime.now():%H:%M:%S} {fmt % a}", flush=True)

    def _local_only(self):
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].lower()
        if host in ALLOWED_HOSTS:
            return True
        self.send_error(403, "this server only answers on local names")
        return False

    def _own_page(self):
        """Browsers name the page that sent a POST. Another website must not change your marks."""
        origin = (self.headers.get("Origin") or "").lower()
        source = origin.partition("://")[2]
        if (not origin or source == (self.headers.get("Host") or "").lower()
                or source.rsplit(":", 1)[0] in EXTRA_HOSTS):
            return True
        self.send_error(403, "this server only takes changes from its own page")
        return False

    def _send(self, code, body, ctype="application/json"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self._local_only():
            return
        path = self.path.split("?")[0]
        if path == "/version":
            return self._send(200, {"version": version()})
        if path in ("/", "/report.html", "/report-rejected.html", "/salary-boards.html"):
            try:
                html = page(
                    SALARY if path == "/salary-boards.html" else ASIDE if path == "/report-rejected.html" else PAGE)
            except Exception as e:
                return self._send(500, f"could not build the report: {e}",
                                  "text/plain; charset=utf-8")
            return self._send(200, html, "text/html; charset=utf-8")
        self.send_error(404)

    def do_POST(self):
        if not self._local_only() or not self._own_page():
            return
        path = self.path.split("?")[0]
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_BODY:
                raise ValueError("payload too large")
            data = json.loads(self.rfile.read(n) or b"{}")
        except (ValueError, json.JSONDecodeError) as e:
            return self._send(400, {"error": str(e)})

        url = (data.get("url") or "").strip()
        if not url.startswith(("http://", "https://")) or len(url) > MAX_URL:
            return self._send(400, {"error": "url must be a job page link"})

        if path == "/mark":
            fields = {k: v for k, v in data.items()
                      if k in ("verdict", "state", "note")}
            if not fields:
                return self._send(400, {"error": "nothing to change"})
            age = data.get('age')
            at = marks.now() - int(age) if isinstance(age, (int, float)) and age >= 0 else None
            try:
                if data.get('undo'):
                    undo_mark(str(data['undo']))
                else:
                    mark_with_undo(url, str(data.get('id') or ''), again=bool(data.get('again')),
                                   context=data.get('context'), at=at, **fields)
            except ValueError as e:
                return self._send(400, {"error": str(e)})
            except OSError as e:
                return self._send(500, {"error": str(e)})
            return self._send(200, {'saved': True, 'at': marks.now()})

        if path == "/rule-report":
            if not (data.get("note") or "").strip() and not data.get("expected"):
                return self._send(400, {"error": "say what is wrong"})
            try:
                context = data.get("context")
                if context is None:
                    # Tabs opened before report context was added still work.
                    row = report.row_for(url)
                    if not row:
                        return self._send(404, {"error": "no such job in the report"})
                    context = dict(company=row["company"], title=row["title"], bucket=row["bucket"],
                                   reasons=row["hard"] + row["soft"])
                if (not isinstance(context, dict)
                        or not all(isinstance(context.get(key), str) for key in ("company", "title", "bucket"))
                        or not isinstance(context.get("reasons"), list)
                        or not all(isinstance(reason, str) for reason in context["reasons"])):
                    raise ValueError("Invalid job details. Reload the page and try again.")
                previous_version = page_version()
                item = rule_reports.add(
                    url,
                    bucket_now=context["bucket"],
                    expected=str(data.get("expected", "")),
                    reasons=context["reasons"],
                    company=context["company"],
                    title=context["title"],
                    note=str(data.get("note", "")), key=str(data.get("key") or ""))
            except (ValueError, TypeError) as e:
                return self._send(400, {"error": str(e)})
            except OSError as e:
                return self._send(500, {"error": str(e)})
            return self._send(200, {"item": item, "version": previous_version})
        self.send_error(404)


class Server(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        error = sys.exc_info()[1]
        if isinstance(error, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
            # A tab that closed or loaded again before the answer. One line, not a traceback.
            print(f"{datetime.datetime.now():%F %T} the browser closed the connection: {type(error).__name__}",
                  file=sys.stderr, flush=True)
            return
        super().handle_error(request, client_address)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=config.PORT)
    ap.add_argument("--no-open", action="store_true",
                    help="do not open a browser tab")
    a = ap.parse_args()
    where = f"http://127.0.0.1:{a.port}"
    httpd = Server((SERVE_HOST, a.port), Handler)
    threading.Thread(target=watch_code, daemon=True).start()
    print(f"{datetime.datetime.now():%F %T} job scan report on {where}, process {os.getpid()}", flush=True)
    print("  marks go to feedback.json, wrong-bucket reports to "
          "rule-reports.json", flush=True)
    if not a.no_open:
        webbrowser.open(where)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")


if __name__ == "__main__":
    main()
