"""Read pages through the real Chrome profile, driven by a Claude in Chrome session.

The scripts call read(url). It writes a request file and waits.
`chrome_bridge.py --next <bridge>/next` is a small MCP server with one tool,
next. It polls the bridge locally and gives the Chrome session the URL when the
page is due. The page script returns the text in the Chrome tool result.
The local relay saves that result on the bridge. The job page does not post
to 127.0.0.1.
"""
import atexit
import shutil
from contextlib import contextmanager
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import random
import re
import secrets
import select
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

import chrome_tabs
import storage
from run_limited import stop


DIRECTORY = 'JOBKIT_CHROME'
MODE = 'JOBKIT_CHROME_MODE'
# A dispatched page must answer within this many seconds.
TIMEOUT = 120
_OWNED = None
# The Google or LinkedIn session that connected() opened in this process.
_FOUND = None
_RESTARTED = 0
_LOCK = threading.Lock()
# The Claude session must ask for work at least this often.
HEARTBEAT = 240
# A page with no saved result is given up this long after the session asks for the next page.
REPLY_GRACE = 20
# At the end of a step the session has this long to close its tab and exit.
STOP_GRACE = 40
# A session that holds one page this long without a result is replaced. So is one that a reader gave up on.
STALL = 90
RESTART_GRACE = 5
RESTARTS = 3
NO_PAGE = 'The Chrome session did not return a page it was sent to.'
NO_CALLS = 'The Chrome session stopped asking for pages.'
NO_REPLY = 'The connected Chrome session did not return the page within 120 seconds.'
GONE = 'The Chrome session was replaced.'
# chrome_pump.sh writes this one. Keep the two texts the same.
QUICK_END = 'Claude in Chrome sessions keep ending at once'
NO_LOGIN = 'Claude is not logged in. Run `claude auth login` in a terminal.'
LIMIT = 'Claude hit a usage limit'
# With one of these, no new session can read a page in this run.
LOST = (QUICK_END, NO_LOGIN, LIMIT, 'BROWSER-MISSING', 'WRONG-PROFILE')
SHOT = 'SCREENSHOT'
SHOT_HEADER = 'X-Jobkit-Screenshot'
# Pause before any page load, and before a load on a site read recently.
GAP_ANY = (6, 10)
GAP_SITE = (15, 22)
GAP_GOOGLE = (20, 30)
# Return WAIT during longer pauses so the local queue client can poll again.
HOLD = 3
IDLE_SLEEP = 8
CHALLENGE_TITLE = re.compile(r'^(just a moment|access denied|attention required|too many requests)', re.I)
CHALLENGE_BODY = re.compile(r'verify (?:that )?you are human|our systems have detected unusual traffic', re.I)


class Unavailable(RuntimeError):
    """The Chrome session could not provide fresh browser evidence."""


def lost(reason):
    """True when the reason says that Claude or Chrome cannot go on in this run."""
    return any(text in (reason or '') for text in LOST)


def enabled():
    return bool(os.environ.get(DIRECTORY))


def _launch(discovery):
    script = Path(__file__).resolve()
    # Not a TemporaryDirectory: Python removes that at exit before stop_pages runs.
    scratch = tempfile.mkdtemp(prefix='jobkit-chrome-session-')
    env = dict(os.environ, TMPDIR=scratch)
    command = [sys.executable, '-B', str(script)]
    if discovery:
        command.append('--discovery')
    bridge = subprocess.Popen(command, stdout=subprocess.PIPE, text=True, env=env, start_new_session=True)
    pump = None
    directory = None
    try:
        if not select.select([bridge.stdout], [], [], 5)[0]:
            raise Unavailable('Chrome bridge did not start')
        try:
            info = json.loads(bridge.stdout.readline())
            directory = Path(info['directory'])
        except (ValueError, KeyError) as error:
            raise Unavailable('Chrome bridge did not start') from error
        log = chrome_tabs.ledger().with_name('chrome-pump.log')
        log.parent.mkdir(parents=True, exist_ok=True)
        pump_command = ['/bin/bash', str(script.with_name('chrome_pump.sh')),
                        str(directory), info['url'], str(log)]
        if discovery:
            pump_command.append('discovery')
        pump = subprocess.Popen(pump_command, start_new_session=True)
        chrome_tabs.add_session(pump.pid, directory, scratch)
        os.environ[DIRECTORY] = str(directory)
        os.environ[MODE] = 'discovery' if discovery else 'pages'
        return dict(bridge=bridge, pump=pump, directory=directory, scratch=scratch)
    except Exception:
        if pump is not None:
            stop(pump, grace=1, session_grace=0)
            chrome_tabs.drop_session(pump.pid)
        bridge.stdout.close()
        stop(bridge, grace=0)
        shutil.rmtree(scratch, ignore_errors=True)
        raise


def _halt(session, grace=STOP_GRACE):
    os.environ.pop(DIRECTORY, None)
    os.environ.pop(MODE, None)
    directory = session['directory']
    try:
        if directory.is_dir():
            (directory / 'finished').touch()
    except OSError:
        pass
    # 'finished' makes the next queue call answer DONE. The session then closes its tab.
    try:
        session['pump'].wait(timeout=grace)
    except subprocess.TimeoutExpired:
        stop(session['pump'], grace=1, session_grace=0)
    chrome_tabs.drop_session(session['pump'].pid)
    try:
        session['bridge'].stdout.close()
    except OSError:
        pass
    # This also closes any tab the session left open.
    stop(session['bridge'], grace=0)
    shutil.rmtree(session['scratch'], ignore_errors=True)


def stop_pages():
    global _OWNED
    with _LOCK:
        if _OWNED is None:
            return
        session = _OWNED
        _OWNED = None
        _halt(session)


def ensure_pages():
    """Keep one signed-in Chrome session for posting and listing reads."""
    if os.environ.get('JOBKIT_PAGE_FIXTURE'):
        return
    global _OWNED
    with _LOCK:
        if enabled():
            if os.environ.get(MODE) == 'discovery':
                raise Unavailable('Chrome is busy with Google or LinkedIn discovery')
            return
        _OWNED = _launch(False)


def stalled(directory):
    """True when the session of this queue folder cannot read more pages, and a new one can."""
    try:
        return (directory / 'stopped').read_text().strip() in (NO_PAGE, NO_CALLS, NO_REPLY)
    except OSError:
        pass
    return any((_age(sent) or 0) > STALL for sent in directory.glob('*.dispatched')
               if not sent.with_suffix('.response').exists())


def keep_pages():
    """Hold the page session in this process, so a stopped worker does not end it.

    A stalled session is replaced. Return the queue folder, which changes when that happens.
    """
    global _OWNED, _RESTARTED
    try:
        with _LOCK:
            if (_OWNED is not None and os.environ.get(MODE) == 'pages' and _RESTARTED < RESTARTS
                    and stalled(_OWNED['directory'])):
                session, _OWNED = _OWNED, None
                _RESTARTED += 1
                print(f'Chrome session stalled. Starting a new one ({_RESTARTED} of {RESTARTS}).',
                      file=sys.stderr, flush=True)
                _halt(session, RESTART_GRACE)
        ensure_pages()
    except Unavailable:
        pass
    return os.environ.get(DIRECTORY)


@contextmanager
def connected():
    if enabled():
        if os.environ.get(MODE) == 'pages':
            if _OWNED is None:
                raise Unavailable('Chrome is already reading posting pages')
            stop_pages()
        else:
            yield
            return
    global _FOUND
    _FOUND = _launch(True)
    try:
        yield
    finally:
        session, _FOUND = _FOUND, None
        if session is not None:
            _halt(session)


def keep_discovery():
    """Replace the Google or LinkedIn session after a page that gave no result, so the next page is read."""
    global _FOUND, _RESTARTED
    with _LOCK:
        if _FOUND is None or _RESTARTED >= RESTARTS or not stalled(_FOUND['directory']):
            return
        session, _FOUND = _FOUND, None
        _RESTARTED += 1
        print(f'Chrome session stalled. Starting a new one ({_RESTARTED} of {RESTARTS}).',
              file=sys.stderr, flush=True)
        _halt(session, RESTART_GRACE)
        _FOUND = _launch(True)


def _age(path):
    try:
        return time.time() - path.stat().st_mtime
    except FileNotFoundError:
        return None


atexit.register(stop_pages)


def _fixture_page(path, url):
    pages = json.loads(Path(path).read_text())
    page = pages.get(url) or {}
    raw = page.get('body', '')
    title = re.search(r'<title>(.*?)</title>', raw, re.I | re.S)
    text = re.sub(r'<[^>]+>', ' ', raw)
    links = [{'href': href, 'text': ' '.join(re.sub(r'<[^>]+>', ' ', label).split())}
             for href, label in re.findall(r'<a\b[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', raw, re.I | re.S)]
    json_ld = re.findall(r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', raw, re.I | re.S)
    return dict(resolved_url=url, page_title=(title.group(1).strip() if title else ''),
                body='\n'.join(filter(None, (' '.join(line.split()) for line in text.splitlines()))), html=raw, links=links, json_ld=json_ld,
                ashby_null=bool(re.search(r'window\.__appData', raw) and re.search(r'"posting"\s*:\s*null', raw)),
                http_status=page.get('status', 404) if page else 404)


def page_key(url):
    """The queue name of a page. After read_again(url) it is a new name, so the saved answer does not count."""
    key = hashlib.sha256(url.encode()).hexdigest()
    directory = os.environ.get(DIRECTORY)
    if directory and (Path(directory) / f'{key}.again').exists():
        return hashlib.sha256(('again ' + url).encode()).hexdigest()
    return key


def read_again(url):
    """Let the next read(url) load the page once more. The page session keeps one answer for each page."""
    directory = os.environ.get(DIRECTORY)
    if directory and Path(directory).is_dir():
        (Path(directory) / f'{hashlib.sha256(url.encode()).hexdigest()}.again').touch()


def read(url):
    try:
        parts = urlsplit(url)
        if parts.scheme not in ('http', 'https') or not parts.hostname or parts.username is not None:
            return {}
    except ValueError:
        return {}
    fixture = os.environ.get('JOBKIT_PAGE_FIXTURE')
    if fixture:
        return _fixture_page(fixture, url)
    keep_discovery()
    if not enabled():
        ensure_pages()
    path = Path(os.environ[DIRECTORY])
    key = page_key(url)
    request = path / f'{key}.request'
    response = path / f'{key}.response'
    dispatched = path / f'{key}.dispatched'
    stopped = path / 'stopped'
    deadline = time.monotonic() + TIMEOUT
    if not path.is_dir():
        raise Unavailable(GONE)
    # A request that ask() queued keeps its place in the queue.
    if not response.exists() and not stopped.exists() and not request.exists():
        storage.write_json(request, {'id': key, 'url': url, 'queued': time.time()})
    while True:
        if response.exists():
            return json.loads(response.read_text())
        if stopped.exists():
            raise Unavailable(stopped.read_text().strip())
        if not path.is_dir():
            raise Unavailable(GONE)
        sent = _age(dispatched)
        beat = _age(path / 'heartbeat')
        queued = _age(request) or 0
        reason = ''
        if sent is not None and sent > TIMEOUT:
            reason = NO_PAGE
        elif sent is None and queued > HEARTBEAT and (beat is None or beat > HEARTBEAT):
            reason = NO_CALLS
        elif time.monotonic() >= deadline and not _moving(path):
            reason = NO_REPLY
        if reason:
            storage.write_text(stopped, reason)
            raise Unavailable(reason)
        time.sleep(0.3)


def _moving(path):
    """True while the session opens or saves other pages, so a page that waits its turn is not lost."""
    ages = [_age(file) for kind in ('*.dispatched', '*.response') for file in path.glob(kind)]
    return any(age is not None and age < TIMEOUT for age in ages)


def _ask(url, key, **extra):
    directory = os.environ.get(DIRECTORY)
    if os.environ.get('JOBKIT_PAGE_FIXTURE') or not directory or os.environ.get(MODE) != 'pages':
        return False
    try:
        parts = urlsplit(url)
        if parts.scheme not in ('http', 'https') or not parts.hostname or parts.username is not None:
            return False
    except ValueError:
        return False
    path = Path(directory)
    request = path / f'{key}.request'
    try:
        if (not path.is_dir() or (path / 'stopped').exists() or request.exists()
                or (path / f'{key}.response').exists()):
            return False
        storage.write_json(request, {'id': key, 'url': url, 'queued': time.time(), **extra})
    except OSError:
        return False
    return True


def ask(url):
    """Queue a page in the open page session and return at once. A later read(url) takes the result."""
    return _ask(url, page_key(url))


def ask_shot(url):
    """Queue one screenshot of a page in the open page session. Return the key for shot(), or None."""
    key = hashlib.sha256(('shot ' + url).encode()).hexdigest()
    return key if _ask(url, key, shot=True) else None


def shot(key):
    """The answer to ask_shot(): a picture or an error. None while Chrome has not answered."""
    directory = os.environ.get(DIRECTORY)
    if not directory:
        return {'error': GONE}
    path = Path(directory)
    try:
        return json.loads((path / f'{key}.response').read_text())
    except (OSError, ValueError):
        pass
    try:
        return {'error': (path / 'stopped').read_text().strip()[:160]}
    except OSError:
        return None if path.is_dir() else {'error': GONE}


def status(page):
    if page.get('http_status'):
        return page['http_status']
    try:
        value = json.loads(page.get('body', ''))
    except ValueError:
        return 0
    if isinstance(value, dict) and value.get('status') in (404, 410):
        return value['status']
    return 0


def same_page(first, second):
    def shape(url):
        parts = urlsplit(url.strip())
        return parts.scheme, (parts.hostname or '').lower(), parts.path.rstrip('/'), parts.query
    try:
        return shape(first) == shape(second)
    except ValueError:
        return first == second


def site(url):
    host = (urlsplit(url).hostname or '').lower()
    labels = host.split('.')
    return '.'.join(labels[-3:] if labels[-2:-1] in (['co'], ['com']) and len(labels[-1]) == 2
                    else labels[-2:])


def gap(range_):
    return random.uniform(*range_)


class Queue:
    def __init__(self, path, discovery=False):
        self.path = path
        self.discovery = discovery
        self.lock = threading.Lock()
        self.last_any = 0.0
        self.next_any = 0.0
        self.last_site = {}
        self.wait_site = {}
        self.blocked = set()
        self.current = None
        self.reply_due = None
        self.shot_page = {}

    def answer(self, key, evidence):
        storage.write_json(self.path / f'{key}.response', evidence)

    def fail(self, key, reason):
        request = json.loads((self.path / f'{key}.request').read_text())
        self.answer(key, {'id': key, 'url': request['url'], 'error': reason[:160]})

    def pending(self):
        items = []
        for file in self.path.glob('*.request'):
            if file.with_suffix('.response').exists():
                continue
            try:
                items.append(json.loads(file.read_text()))
            except ValueError:
                continue
        return sorted(items, key=lambda item: item.get('queued', 0))

    def due(self, item, now):
        name = site(item['url'])
        at = max(self.last_any + self.next_any,
                 self.last_site.get(name, 0) + self.wait_site.get(name, 0))
        return at - now

    def take(self):
        """Return ('go', item), ('wait', seconds) or ('idle', None)."""
        with self.lock:
            if self.current:
                # The session asked for the next page. Give the relay a short time to
                # save the result of this one, then answer it as unread and move on.
                if not (self.path / f'{self.current}.response').exists():
                    now = time.monotonic()
                    self.reply_due = self.reply_due or now + REPLY_GRACE
                    if now < self.reply_due:
                        return 'wait', min(max(self.reply_due - now, 0.5), HOLD)
                    self.fail(self.current, 'Chrome returned no result for this page')
                self.current = None
                self.reply_due = None
                self.shot_page = {}
            items = self.pending()
            now = time.time()
            ready = []
            for item in items:
                if site(item['url']) in self.blocked:
                    self.answer(item['id'], {'id': item['id'], 'url': item['url'], 'blocked': True,
                                             'error': 'The site blocked this Chrome session earlier in the run'})
                    continue
                ready.append((self.due(item, now), item))
            if not ready:
                return 'idle', None
            delay, item = min(ready, key=lambda pair: pair[0])
            if delay > 0:
                return 'wait', delay
            name = site(item['url'])
            self.last_any = now
            self.next_any = gap(GAP_ANY)
            self.last_site[name] = now
            self.wait_site[name] = gap(GAP_GOOGLE if name.startswith('google.') else GAP_SITE)
            self.current = item['id']
            (self.path / f"{item['id']}.dispatched").touch()
            return 'go', item

    def receive(self, evidence):
        with self.lock:
            key = self.current
            if not key:
                return False
            request = json.loads((self.path / f'{key}.request').read_text())
            # The relay says which page the session had open. A late result of an earlier page is not this one.
            opened = evidence.pop('requested_url', None)
            if opened and not same_page(opened, request['url']):
                return False
            picture = evidence.get('screenshot')
            if request.get('shot'):
                if not picture:
                    # The page text came first. The picture of the same page ends this request.
                    self.shot_page.update({name: evidence[name] for name in ('resolved_url', 'page_title', 'http_status')
                                           if evidence.get(name)})
                    return True
                self.current = None
                self.reply_due = None
                self.answer(key, {'id': key, 'url': request['url'], 'screenshot': picture,
                                  'media_type': evidence.get('media_type', 'image/jpeg'),
                                  'taken_at': time.strftime('%Y-%m-%dT%H:%M:%S%z'), **self.shot_page})
                self.shot_page = {}
                return True
            if picture:
                return False
            failure = evidence.get('discovery_error') or evidence.get('relay_error')
            if failure:
                self.current = None
                self.reply_due = None
                self.fail(key, failure)
                return True
            if 'google_links' in evidence:
                actual = urlsplit(evidence['resolved_url'])
                if (urlsplit(request['url']).hostname != 'www.google.com' or actual.hostname != 'www.google.com'
                        or not actual.path.startswith(('/search', '/sorry/'))):
                    return False
            if evidence.get('linkedin_relay') or 'linkedin_items' in evidence:
                expected = urlsplit(request['url'])
                actual = urlsplit(evidence['resolved_url'])
                login = evidence.get('linkedin_login') and re.search(r'/login|/checkpoint|/authwall', actual.path)
                search = ('linkedin_items' in evidence and expected.path.startswith('/jobs/search')
                          and actual.path.startswith('/jobs/search'))
                feed = (expected.path.rstrip('/') == '/feed'
                        and re.match(r'^/feed(?:/|$)', actual.path)
                        and not actual.path.startswith('/feed/update/'))
                if (site(request['url']) != 'linkedin.com' or actual.hostname not in ('www.linkedin.com', 'linkedin.com')
                        or (actual.path.rstrip('/') != expected.path.rstrip('/') and not (login or search or feed))):
                    return False
            self.current = None
            self.reply_due = None
            title, body = evidence.get('page_title', ''), evidence.get('body', '')
            challenge = (evidence.get('blocked') or evidence.get('http_status') in (403, 429)
                         or '/sorry/' in evidence.get('resolved_url', '')
                         or CHALLENGE_TITLE.search(title or '')
                         or CHALLENGE_BODY.search(body[:1500]))
            if challenge:
                self.blocked.add(site(request['url']))
                self.answer(key, {'id': key, 'url': request['url'], 'blocked': True,
                                  'http_status': evidence.get('http_status'),
                                  'resolved_url': evidence.get('resolved_url', ''),
                                  'error': 'The site blocked Chrome'})
            else:
                self.answer(key, {'id': key, 'url': request['url'],
                                  'resolved_url': evidence.get('resolved_url', ''),
                                  'page_title': title, 'body': body,
                                  'html': evidence.get('html', ''),
                                  'links': evidence.get('links', []),
                                  'json_ld': evidence.get('json_ld', []),
                                  'ashby_null': evidence.get('ashby_null', False),
                                  'greenhouse_embed': evidence.get('greenhouse_embed'),
                                  'http_status': evidence.get('http_status'),
                                  'truncated': evidence.get('truncated', False),
                                  'links_total': evidence.get('links_total'),
                                  'google_links': evidence.get('google_links', []),
                                  'linkedin_items': evidence.get('linkedin_items', []),
                                  'linkedin_login': evidence.get('linkedin_login', False)})
            return True


def page(state, detail='', wait=0):
    html = (f'<!doctype html><meta charset="utf-8"><title>Job scan bridge: {state}</title>'
            f'<p id="jobscan-bridge" data-wait="{wait:.0f}">{state}</p><p>{detail}</p>').encode()
    return html


def serve(discovery=False):
    with tempfile.TemporaryDirectory(prefix='jobkit-chrome-') as directory:
        path = Path(directory)
        route = '/' + secrets.token_urlsafe(24)
        queue = Queue(path, discovery=discovery)

        class Bridge(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def reply(self, code, body=b'', location=None, shot=False):
                self.send_response(code)
                if location:
                    self.send_header('Location', location)
                if shot:
                    self.send_header(SHOT_HEADER, '1')
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Cache-Control', 'no-store')
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path != route + '/next':
                    self.reply(404)
                    return
                deadline = time.time() + HOLD
                while True:
                    try:
                        (path / 'ready').touch()
                        (path / 'heartbeat').touch()
                    except OSError:
                        self.reply(200, page('DONE', 'the queue folder is gone'))
                        return
                    if (path / 'stopped').exists():
                        self.reply(200, page('DONE', 'stopped'))
                        return
                    kind, value = queue.take()
                    if kind == 'go':
                        self.reply(302, location=value['url'], shot=bool(value.get('shot')))
                        return
                    if (path / 'finished').exists() and kind == 'idle':
                        self.reply(200, page('DONE', 'finished'))
                        return
                    left = deadline - time.time()
                    if left <= 0:
                        if kind == 'wait':
                            self.reply(200, page('WAIT', wait=min(value, 30) + 0.5))
                        else:
                            self.reply(200, page('IDLE', wait=IDLE_SLEEP))
                        return
                    time.sleep(min(left, value if kind == 'wait' else 0.5, 1.0))

            def do_POST(self):
                if self.path != route + '/evidence':
                    self.reply(404)
                    return
                try:
                    length = int(self.headers.get('Content-Length', 0))
                    if not 0 < length <= 20_000_000:
                        raise ValueError
                    evidence = json.loads(parse_qs(self.rfile.read(length).decode())['evidence'][0])
                    if not isinstance(evidence, dict):
                        raise ValueError
                except (KeyError, ValueError, UnicodeDecodeError):
                    self.reply(400, page('ERROR', 'invalid evidence'))
                    return
                saved = queue.receive(evidence)
                self.reply(200, page('SAVED' if saved else 'UNEXPECTED'))

        with ThreadingHTTPServer(('127.0.0.1', 0), Bridge) as server:
            url = f'http://127.0.0.1:{server.server_port}{route}'
            script = DISCOVERY_JS if discovery else PUMP_JS
            storage.write_text(path / 'pump.js', script)
            print(json.dumps({'directory': directory, 'url': url + '/next',
                              'script': str(path / 'pump.js')}), flush=True)
            server.serve_forever()


# Chrome blocks a result part that has "=" together with ";" or "&", and cuts the whole
# result at 50 KB. Both scripts write "=" and "&" as JSON escapes. The page script also
# trims the page until the rendered result is under 44 KB: the body down to 12000 characters,
# then links and JSON-LD, then the rest of the body. A cut sets truncated and links_total.
PUMP_JS = r"""await (async()=>{const S=t=>new Promise(r=>setTimeout(r,t)),m=document.querySelector('#jobscan-bridge');if(m){await S(Math.min(+m.dataset.wait||0,30)*1e3);return m.textContent}const t0=Date.now(),wd=location.hostname.endsWith('.myworkdayjobs.com');await S(1500);while(Date.now()-t0<12e3){const x=document.body?.innerText??'';if(x.trim().length>200&&!(wd&&/^\s*Loading\s*$/m.test(x)))break;await S(500)}const pre=document.body?.querySelector(':scope > pre')?.textContent;const scrubUrl=u=>{try{const x=new URL(u,location.href);return x.origin+x.pathname}catch{return String(u||'').split(/[?#]/,1)[0]}};const scrub=s=>String(s||'').replace(/https?:\/\/[^\s"'<>\\]+/g,scrubUrl);const body=scrub(pre??document.body?.innerText??'').slice(0,3e6);let st=null;try{st=performance.getEntriesByType('navigation')[0]?.responseStatus||null}catch{}const seen=new Set,links=[...document.querySelectorAll('a[href]')].map(a=>({href:scrubUrl(a.href),text:(a.innerText||'').replace(/\s+/g,' ').trim().slice(0,120)})).filter(a=>!seen.has(a.href+' '+a.text)&&seen.add(a.href+' '+a.text));const json_ld=[...document.querySelectorAll('script[type="application/ld+json"]')].map(s=>scrub(s.textContent||'')).filter(s=>s).slice(0,20);let ashby_null=false;try{const h=document.documentElement.innerHTML;ashby_null=/window\.__appData/.test(h)&&/"posting"\s*:\s*null/.test(h)}catch{}let greenhouse_embed=null;try{const f=document.querySelector('iframe[src*="greenhouse.io/embed/job_app"]')||document.querySelector('script[src*="greenhouse.io/embed/job_board/js"]');if(f){const u=new URL(f.src);greenhouse_embed={board:u.searchParams.get('for')||'',token:u.searchParams.get('token')||''}}}catch{}const B=String.fromCharCode(92),pack=o=>{const t=Array.from(JSON.stringify(o).replace(/[=&]/g,c=>B+'u00'+c.charCodeAt(0).toString(16))),p=[];for(let i=0;i<t.length;i+=900)p.push(t.slice(i,i+900).join(''));return p};let b=body.length,l=Math.min(links.length,400),j=1/0,parts;for(;;){let n=0;const ld=json_ld.filter(s=>(n+=s.length)<=j),o={resolved_url:scrubUrl(location.href)+(/[?&]gh_jid=\d+/.exec(location.search)?.[0].replace('&','?')??''),page_title:document.title.slice(0,300),body:body.slice(0,b),http_status:st,links:links.slice(0,l),json_ld:ld,ashby_null,greenhouse_embed};if(b<body.length||l<links.length||ld.length<json_ld.length){o.truncated=true;o.links_total=links.length}parts=pack(o);const size=new TextEncoder().encode(JSON.stringify(parts,null,2)).length;if(size<=44e3||!(b+l+ld.length))break;const f=Math.min(.8,4e4/size);if(b>12e3)b=Math.max(12e3,Math.floor(b*f));else if(l+ld.length){l=Math.floor(l*f);j=Math.floor(Math.min(j,n)*f)}else b=Math.floor(b*f)}return parts})();
"""


DISCOVERY_JS = r"""await (async () => {
if (globalThis.jobKitContinueFeed) return globalThis.jobKitContinueFeed();
const S = ms => new Promise(resolve => setTimeout(resolve, ms));
await S(1200);
const pathname = location.pathname;
const page = {resolved_url: location.origin + pathname, page_title: document.title,
  http_status: performance.getEntriesByType('navigation')[0]?.responseStatus || null};
const snapshot = value => {
  const escape = String.fromCharCode(92) + 'u00';
  const text = Array.from(JSON.stringify({...page, ...value})
    .replace(/[=&]/g, mark => escape + mark.charCodeAt(0).toString(16)));
  const width = 900;
  const parts = [];
  for (let i = 0; i < text.length; i += width) parts.push(text.slice(i, i + width).join(''));
  return parts;
};
if (location.hostname === 'www.google.com') {
  const boards = /(^jobs\.lever\.co$|^(?:job-)?boards\.greenhouse\.io$|^jobs\.ashbyhq\.com$|^apply\.workable\.com$|^jobs\.smartrecruiters\.com$|\.myworkdayjobs\.com$|\.teamtailor\.com$|\.recruitee\.com$|\.breezy\.hr$|^ats\.rippling\.com$)/i;
  const unwrap = raw => {
    try {
      let href = new URL(raw, location.origin);
      if (href.hostname === 'www.google.com' && href.pathname === '/url') {
        const target = href.searchParams.get('q') || href.searchParams.get('url');
        if (!target) return null;
        href = new URL(target);
      }
      return href;
    } catch { return null; }
  };
  const google_links = [...new Set([...document.querySelectorAll('a[href]')].flatMap(link => {
    const href = unwrap(link.getAttribute('href'));
    if (!href || href.protocol !== 'https:' || !boards.test(href.hostname)) return [];
    return [href.origin + href.pathname];
  }))].slice(0, 25);
  const blocked = /our systems have detected unusual traffic/i.test((document.body?.innerText || '').slice(0, 1500));
  return snapshot({google_links, blocked});
}
const login = /\/login|\/checkpoint|\/authwall/i.test(pathname);
const jobs = pathname.startsWith('/jobs/search');
const feed = /^\/feed(?:\/|$)/.test(pathname) && !pathname.startsWith('/feed/update/');
if (['www.linkedin.com', 'linkedin.com'].includes(location.hostname) && (jobs || feed || login)) {
  const clean = text => (text || '').replace(/\s+/g, ' ').trim();
  const items = new Map();
  if (jobs) {
    const links = 'a[href*="/jobs/view/"]';
    const cards = '[componentkey^="job-card-component-ref-"]';
    for (let attempt = 0; attempt < 8 && !document.querySelector(cards + ', ' + links); attempt++) await S(500);
    // The search results page has no link on a job card, and LinkedIn can drop the remote filter of the search.
    for (const card of document.querySelectorAll(cards)) {
      const id = card.getAttribute('componentkey').match(/(\d+)$/)?.[1];
      const lines = (card.innerText || '').split('\n').map(clean).filter(Boolean);
      const at = lines.findIndex((line, n) => n > 1 && /\(remot[eoa]\)$/i.test(line));
      const [title, company, place] = at < 0 ? [] : lines.slice(at - 2);
      if (!id || !title || items.has(id)) continue;
      items.set(id, {url: 'https://www.linkedin.com/jobs/view/' + id + '/', title: title.slice(0, 140),
        company: (company || '').slice(0, 90), evidence: place.slice(0, 100),
        posted: card.querySelector('time')?.dateTime?.slice(0, 10) || ''});
    }
    if (!items.size && /No results found|Nenhum resultado/i.test((document.querySelector('main') || document.body).innerText.slice(0, 400)))
      return snapshot({discovery_error: 'LinkedIn search returned no results'});
    for (const link of document.querySelector(cards) ? [] : document.querySelectorAll(links)) {
      const path = (link.getAttribute('href') || '').split(/[?#]/, 1)[0];
      const id = path.match(/(?:\/|-)(\d+)\/?$/)?.[1];
      const card = link.closest('[data-job-id], li') || link.parentElement;
      const title = clean(link.querySelector('[aria-hidden="true"]')?.textContent || link.innerText);
      if (!id || !title || items.has(id)) continue;
      const company = clean(card.querySelector('.artdeco-entity-lockup__subtitle, .base-search-card__subtitle, .job-card-container__company-name')?.textContent);
      const locationText = clean(card.querySelector('.artdeco-entity-lockup__caption, .job-search-card__location, .job-card-container__metadata-item')?.textContent);
      items.set(id, {url: 'https://www.linkedin.com/jobs/view/' + id + '/', title: title.slice(0, 140),
        company: company.slice(0, 90), evidence: locationText.slice(0, 100) || 'Apply on LinkedIn.',
        posted: card.querySelector('time')?.dateTime?.slice(0, 10) || ''});
      if (items.size >= 16) break;
    }
  } else if (feed) {
    const postLinks = '[data-urn*="activity"], a[href*="/feed/update/"], a[href*="/posts/"]';
    const cards = 'main [role="listitem"][componentkey^="update-card-focus"]';
    const add = (type, id, text) => {
      if (text.length < 40 || items.has(id)) return;
      items.set(id, {url: 'https://www.linkedin.com/feed/update/urn:li:' + type + ':' + id + '/',
        title: text.slice(0, 100), evidence: text.slice(0, 300), text: text.slice(0, 2500), posted: ''});
    };
    const postText = element => clean(element?.innerText).replace(/https?:\/\/\S+/g, '');
    for (let i = 0; i < 8 && !document.querySelector(postLinks + ', ' + cards); i++) await S(500);
    for (let i = 0; i < 5; i++) { window.scrollBy(0, 1200); await S(650); }
    for (const post of document.querySelectorAll(postLinks)) {
      const href = (post.getAttribute('href') || '').split(/[?#]/, 1)[0];
      const id = ((post.getAttribute('data-urn') || '') + ' ' + href).match(/activity(?::|%3A|-)(\d+)/i)?.[1];
      const root = post.closest('[data-urn], article, [data-view-name="feed-full-update"]') || post.closest('div');
      if (id) add('activity', id, postText(root || post));
      if (items.size >= 10) break;
    }
    if (!items.size) {
      // New feed cards expose the post identifier in the Embed preview.
      const until = Date.now() + 50000;
      const waitFor = async (find, milliseconds = 1400, limit = until) => {
        const deadline = Math.min(limit, Date.now() + milliseconds);
        while (Date.now() < deadline) {
          const element = find();
          if (element) return element;
          await S(100);
        }
      };
      const promoted = /^\s*(?:promoted|promovido|patrocinado)(?:\s|$)/im;
      const embedLabel = /^(?:embed this post|incorporar (?:esta|essa) publicação)$/i;
      const deepAll = (selector, root = document) => {
        const found = [...root.querySelectorAll(selector)];
        for (const node of root.querySelectorAll('*')) {
          if (node.shadowRoot) found.push(...deepAll(selector, node.shadowRoot));
        }
        return found;
      };
      const labelOf = el => {
        const id = el.getAttribute('aria-labelledby');
        const root = el.getRootNode();
        const named = id && ((root.getElementById && root.getElementById(id)) || document.getElementById(id));
        return clean(named?.textContent || el.getAttribute('aria-label') || el.querySelector('h1,h2')?.textContent);
      };
      const findDialog = () => deepAll('[data-test-modal][role="dialog"]')
        .find(el => el.getClientRects().length && (embedLabel.test(labelOf(el)) ||
          el.querySelector('iframe[src*="/embed/feed/update/"]')));
      const candidates = [...document.querySelectorAll(cards)].slice(0, 10);
      let menus = 0, dialogs = 0, index = 0;
      const finish = () => items.size
        ? snapshot({linkedin_login: login, linkedin_items: [...items.values()]})
        : snapshot({discovery_error: 'LinkedIn feed exposed no post link (' +
            candidates.length + ' feed cards, ' + menus + ' embed menu items, ' + dialogs + ' preview dialogs)'});
      const readDialog = async (dialog, text) => {
        const embeddedLink = await waitFor(() => {
          const src = dialog.querySelector('iframe[src*="/embed/feed/update/"]')?.getAttribute('src') || '';
          const code = dialog.querySelector('input,textarea')?.value || '';
          return (src || code).match(/https:\/\/www\.linkedin\.com\/embed\/feed\/update\/urn:li:(activity|share|ugcPost):(\d+)/);
        }, 4000, Infinity);
        if (embeddedLink) add(embeddedLink[1], embeddedLink[2], text);
        const close = dialog.querySelector('button[aria-label="Close modal"], button[aria-label="Fechar modal"]')
          || deepAll('button[aria-label="Close modal"], button[aria-label="Fechar modal"]')
            .find(button => button.getClientRects().length);
        if (!close) return finish();
        close.click();
        const closed = await waitFor(() => !dialog.isConnected || !dialog.getClientRects().length);
        return closed ? nextCard() : finish();
      };
      const nextCard = async () => {
        while (index < candidates.length && Date.now() < until) {
          const card = candidates[index++];
          const control = card.querySelector('button[aria-label*="control menu for post" i], button[aria-label*="menu de controle" i]');
          const text = postText(card);
          if (!control || text.length < 40 || promoted.test(card.innerText)) continue;
          control.scrollIntoView({block: 'center'});
          await S(200);
          if (!control.isConnected) continue;
          control.click();
          const embed = await waitFor(() => [...document.querySelectorAll('[role="menuitem"]')].find(item =>
            embedLabel.test(clean(item.innerText || item.textContent))));
          if (!embed) { control.click(); continue; }
          menus++;
          const bounds = embed.getBoundingClientRect();
          const x = Math.round(bounds.left + bounds.width / 2);
          const y = Math.round(bounds.top + bounds.height / 2);
          if (!embed.contains(document.elementFromPoint(x, y))) { control.click(); continue; }
          globalThis.jobKitContinueFeed = async () => {
            delete globalThis.jobKitContinueFeed;
            const dialog = await waitFor(findDialog, 5500, Infinity);
            if (!dialog) {
              const again = deepAll('[role="menuitem"]').find(item =>
                embedLabel.test(clean(item.innerText || item.textContent)) && item.getClientRects().length);
              if (again && (globalThis.jobKitEmbedTries = (globalThis.jobKitEmbedTries || 0) + 1) < 3) {
                const rect = again.getBoundingClientRect();
                globalThis.jobKitContinueFeed = globalThis.jobKitContinueFeed || (async () => {});
                const retryX = Math.round(rect.left + rect.width / 2);
                const retryY = Math.round(rect.top + rect.height / 2);
                globalThis.jobKitContinueFeed = async () => {
                  delete globalThis.jobKitContinueFeed;
                  const opened = await waitFor(findDialog, 5500, Infinity);
                  if (!opened) return finish();
                  dialogs++;
                  return readDialog(opened, text);
                };
                return `JOBKIT_CLICK_EMBED:${retryX},${retryY}`;
              }
              return finish();
            }
            dialogs++;
            globalThis.jobKitEmbedTries = 0;
            return readDialog(dialog, text);
          };
          return `JOBKIT_CLICK_EMBED:${x},${y}`;
        }
        return finish();
      };
      return nextCard();
    }
  }
  return snapshot({linkedin_login: login, linkedin_items: [...items.values()]});
}
const route = pathname.split('/').slice(0, pathname.startsWith('/feed/') ? 3 : 2).join('/');
return snapshot({discovery_error: 'Chrome opened an unexpected page: ' + location.hostname + route});
})();
"""


def post_evidence(endpoint, evidence):
    connection = http.client.HTTPConnection('127.0.0.1', endpoint.port, timeout=10)
    try:
        connection.request('POST', endpoint.path.rsplit('/', 1)[0] + '/evidence',
                           urlencode({'evidence': json.dumps(evidence)}))
        reply = connection.getresponse()
        return 'saved' if reply.status == 200 and b'>SAVED<' in reply.read() else 'rejected'
    except (OSError, http.client.HTTPException) as error:
        return type(error).__name__
    finally:
        connection.close()


def discovery_result(body):
    return 'JOBKIT_PART:' in body or 'JOBKIT_CLICK_EMBED:' in body


def usable_evidence(evidence):
    if not isinstance(evidence, dict) or not evidence.get('resolved_url'):
        return None
    if ('body' in evidence or 'google_links' in evidence or 'linkedin_items' in evidence
            or evidence.get('discovery_error') or evidence.get('blocked') or evidence.get('linkedin_login')):
        return evidence
    return None


def page_evidence(body):
    """Read the posting JSON returned by the page script."""
    text = body.split('\n\nTab Context:', 1)[0].strip()
    start = text.find('{')
    if start < 0:
        return None
    try:
        evidence, _end = json.JSONDecoder().raw_decode(text[start:])
    except json.JSONDecodeError:
        return None
    return usable_evidence(evidence)


def page_parts(body):
    """Join the JSON strings returned in one Chrome tool result."""
    text = body.split('\n\nTab Context:', 1)[0].strip()
    if not text.startswith('['):
        return None
    try:
        parts = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(parts, list) or not parts or not all(isinstance(part, str) for part in parts):
        return None
    # A blocked part inside a text field still joins into valid JSON. Never save it.
    if any(part.startswith('[BLOCKED:') for part in parts):
        return None
    try:
        evidence = json.loads(''.join(parts))
    except json.JSONDecodeError:
        return None
    return usable_evidence(evidence)


def unreadable(body):
    """Say why a page script result cannot be used. Other script results give ''."""
    text = body.split('\n\nTab Context:', 1)[0].strip()
    if '[BLOCKED:' in text:
        return 'Chrome blocked part of the page result'
    if 'OUTPUT TRUNCATED' in text:
        return 'Chrome cut the page result at its size limit'
    if text.startswith(('[', '{')):
        return 'Chrome returned an unreadable page result'
    return ''


IMAGE_DATA = re.compile(r'("type": ?"base64"[^{}]*?"data": ?")[A-Za-z0-9+/=]+')


def other_script(arguments):
    """The session ran a script of its own, so the result says nothing about the page script."""
    steps = [arguments] + [step.get('input') or {} for step in arguments.get('actions') or [] if isinstance(step, dict)]
    scripts = [step['text'] for step in steps if step.get('action') == 'javascript_exec' and step.get('text')]
    return bool(scripts) and not any('jobKitContinueFeed' in text or '#jobscan-bridge' in text for text in scripts)


def note_tab(tabs, arguments, block):
    """Keep the ledger of the tabs this session uses, so a stopped session leaves none."""
    text = '\n'.join(part.get('text', '') for part in block.get('content') or [] if isinstance(part, dict))
    closed = None if block.get('is_error') else re.search(r'Closed tab (\d+)', text)
    if closed:
        tabs.forget(closed[1])
        return None
    used = re.search(r'Executed on tabId: (\d+)', text)
    if used:
        landed = re.search(r'Navigated to (\S+)', text)
        # Chrome lists each tab as: tabId 1: "title" ("url"). This is where a redirect ended.
        shown = dict(re.findall(r'tabId (\d+): .*\("([^"\s]+)"\)', text.rsplit('Tab Context:', 1)[-1]))
        tabs.note(used[1], arguments.get('url'), landed and landed[1], shown.get(used[1]))
    return used and used[1]


def opened_url(name, arguments):
    """The URL that a navigate call, alone or in a batch, sends the tab to."""
    steps = [{'name': name, 'input': arguments}]
    if name.endswith('__browser_batch'):
        steps = [step for step in arguments.get('actions') or [] if isinstance(step, dict)]
    urls = [(step.get('input') or {}).get('url') for step in steps
            if str(step.get('name', '')).endswith('navigate') and isinstance(step.get('input'), dict)]
    urls = [url for url in urls if isinstance(url, str) and url.startswith(('http://', 'https://'))]
    return urls[-1] if urls else None


def relay_chrome_output(next_url, trace_path):
    """Save each page result on the bridge, and record the tabs the session uses."""
    endpoint = urlsplit(next_url)
    text_calls = set()
    javascript_calls = set()
    calls = {}
    tabs = chrome_tabs.Tabs()
    parts = []
    opened = None

    def post(evidence):
        return post_evidence(endpoint, dict(evidence, requested_url=opened) if opened else evidence)
    with open(trace_path, 'w') as trace:
        for line in sys.stdin:
            if not line.startswith('{'):
                trace.write(line)
                continue
            event = json.loads(line)
            message = event.get('message')
            blocks = message.get('content') or [] if isinstance(message, dict) else []
            forwarded = False
            for block in blocks:
                if not isinstance(block, dict):
                    continue
                if block.get('type') == 'tool_use' and block['name'].endswith('__get_page_text'):
                    text_calls.add(block['id'])
                if block.get('type') == 'tool_use' and block['name'].endswith('__javascript_tool'):
                    javascript_calls.add(block['id'])
                if block.get('type') == 'tool_use':
                    calls[block['id']] = block.get('input') or {}
                    opened = opened_url(block['name'], calls[block['id']]) or opened
                if block.get('type') != 'tool_result':
                    continue
                call = block.get('tool_use_id')
                arguments = calls.pop(call, {})
                tab = note_tab(tabs, arguments, block)
                for part in block.get('content') or []:
                    if not isinstance(part, dict):
                        continue
                    picture = part.get('source') if part.get('type') == 'image' else None
                    if picture:
                        if picture.get('type') == 'base64' and picture.get('data'):
                            state = post({'screenshot': picture['data'],
                                          'media_type': picture.get('media_type', 'image/jpeg')})
                            trace.write(json.dumps({'type': 'screenshot_relay', 'status': state}) + '\n')
                            forwarded = forwarded or state == 'saved'
                        continue
                    # One browser_batch call labels each result. Read its script result like a single call.
                    body, batched = re.subn(r'^\[javascript_tool(?::\w+)?\]\s*', '', part.get('text', ''))
                    scripted = batched or call in javascript_calls
                    piece = re.search(r'JOBKIT_PART:(\d+)/(\d+):([^\r\n]*)', body)
                    if piece:
                        forwarded = True
                        index, total = map(int, piece.groups()[:2])
                        if index == 1:
                            parts.clear()
                        if index != len(parts) + 1 or not index <= total <= 80:
                            trace.write(json.dumps({'type': 'discovery_snapshot', 'status': 'missing part'}) + '\n')
                            continue
                        parts.append(piece[3])
                        if index < total:
                            continue
                        try:
                            evidence = json.loads(''.join(parts))
                            state = post(evidence)
                        except json.JSONDecodeError as error:
                            state = f'invalid snapshot ({error.msg} at {error.pos})'
                        except (KeyError, ValueError):
                            state = 'invalid snapshot'
                        event = {'type': 'discovery_snapshot', 'status': state}
                        if state == 'rejected':
                            url = urlsplit(evidence.get('resolved_url', ''))
                            event['page'] = url.hostname, url.path
                        trace.write(json.dumps(event) + '\n')
                        parts.clear()
                        continue
                    if not discovery_result(body):
                        evidence = page_parts(body)
                        if evidence is None and scripted:
                            evidence = page_evidence(body)
                        if evidence:
                            if tab:
                                # A redirect can end on a host the session never asked for.
                                tabs.note(tab, evidence.get('resolved_url'))
                            state = post(evidence)
                            trace.write(json.dumps({'type': 'page_relay', 'status': state,
                                                    'title': evidence.get('page_title', ''),
                                                    'body_len': len(evidence.get('body') or ''),
                                                    'truncated': evidence.get('truncated', False)}) + '\n')
                            forwarded = True
                            continue
                        reason = (scripted and not block.get('is_error') and not other_script(arguments)
                                  and unreadable(body))
                        if reason:
                            # Fail the page now. The session must not wait on a result that cannot arrive.
                            state = post({'relay_error': reason})
                            trace.write(json.dumps({'type': 'page_relay', 'status': state, 'error': reason}) + '\n')
                    if call not in text_calls:
                        continue
                    match = re.match(r'Title: ([^\n]*)\nURL: (https://www\.linkedin\.com/[^\n]+)\n(.*)',
                                     body, re.S)
                    if not match:
                        continue
                    title, url, body = match.groups()
                    path = urlsplit(url).path
                    if not path.startswith(('/jobs/view/', '/posts/', '/feed/update/')):
                        continue
                    forwarded = True
                    evidence = dict(resolved_url=url, page_title=title, body=body.strip(),
                                    linkedin_relay=True)
                    state = post(evidence)
                    trace.write(json.dumps({'type': 'linkedin_relay', 'status': state}) + '\n')
            if not forwarded:
                trace.write(IMAGE_DATA.sub(r'\1', line))
            trace.flush()
        closed = tabs.close_left()
        if closed:
            trace.write(json.dumps({'type': 'tab_sweep', **closed}) + '\n')


def session_result(trace_path, directory):
    """Print what the session said last. Stop the pump when Claude or Chrome cannot go on."""
    events = []
    with open(trace_path) as trace:
        for line in trace:
            if line.startswith('{'):
                try:
                    events.append(json.loads(line))
                except ValueError:
                    pass
    for event in events:
        if not isinstance(event, dict) or event.get('type') != 'result':
            continue
        result = (event.get('result') or '').strip()
        print(result)
        reason = ''
        if result in ('BROWSER-MISSING', 'WRONG-PROFILE'):
            reason = result
        # Only a failed session is a Claude limit. A normal report can quote a site that says "rate limit".
        elif event.get('is_error') and (event.get('api_error_status') == 429
                                        or re.search(r'hit your .*limit|usage limit', result, re.I)):
            reason = f'{LIMIT}: {result[:120]}'
        elif event.get('is_error') and re.match(r'Failed to authenticate|Not logged in|Invalid API key', result, re.I):
            reason = f'{NO_LOGIN} Claude said: {result[:120]}'
        if reason:
            try:
                storage.write_text(Path(directory) / 'stopped', reason + '\n')
            except OSError:
                pass


def next_page(next_url):
    endpoint = urlsplit(next_url)
    time.sleep(2)
    while True:
        conn = http.client.HTTPConnection('127.0.0.1', endpoint.port, timeout=15)
        try:
            conn.request('GET', endpoint.path)
            response = conn.getresponse()
            body = response.read().decode()
            if response.status == 302:
                url = urljoin(endpoint.geturl(), response.getheader('Location'))
                return f'{url}\n{SHOT}' if response.getheader(SHOT_HEADER) else url
            if response.status != 200:
                raise RuntimeError(f'Queue returned HTTP {response.status}')
            for state in ('DONE', 'IDLE'):
                if f'>{state}</p>' in body:
                    if state == 'IDLE':
                        time.sleep(IDLE_SLEEP)
                    return state
            if '>WAIT</p>' not in body:
                raise RuntimeError('Unknown queue response')
        finally:
            conn.close()


def serve_next(next_url):
    for line in sys.stdin:
        msg = json.loads(line)
        if 'id' not in msg:
            continue
        reply = dict(jsonrpc='2.0', id=msg['id'])
        method = msg['method']
        if method == 'initialize':
            reply['result'] = dict(protocolVersion='2024-11-05', capabilities={'tools': {}},
                                   serverInfo=dict(name='scan', version='1'))
        elif method == 'tools/list':
            reply['result'] = {'tools': [dict(name='next', description='Get the next scan URL, IDLE or DONE',
                                             inputSchema={'type': 'object', 'properties': {}})]}
        elif method == 'tools/call' and msg['params']['name'] == 'next':
            try:
                reply['result'] = {'content': [dict(type='text', text=next_page(next_url))]}
            except Exception as exc:
                reply['result'] = dict(isError=True, content=[dict(type='text', text=str(exc))])
        elif method == 'ping':
            reply['result'] = {}
        else:
            reply['error'] = dict(code=-32601, message='Unknown method')
        print(json.dumps(reply), flush=True)


if __name__ == '__main__':
    try:
        if len(sys.argv) == 4 and sys.argv[1] == '--relay':
            relay_chrome_output(sys.argv[2], sys.argv[3])
        elif len(sys.argv) == 3 and sys.argv[1] == '--next':
            serve_next(sys.argv[2])
        elif len(sys.argv) == 4 and sys.argv[1] == '--result':
            session_result(sys.argv[2], sys.argv[3])
        else:
            serve(discovery=sys.argv[1:] == ['--discovery'])
    except KeyboardInterrupt:
        sys.exit(0)
