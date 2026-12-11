"""Read pages through the real Chrome profile, driven by a Claude in Chrome session.

The scripts call read(url). It writes a request file and waits.
`chrome_bridge.py --next <bridge>/next` is a small MCP server with one tool,
next. It polls the bridge locally and gives the Chrome session the URL when the
page is due. The page posts its own text back to
<bridge>/evidence as a form, so the text never passes through the model.
Chrome blocks fetch() from a public page to 127.0.0.1, but not a form post.
"""
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import random
import re
import secrets
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

import storage


DIRECTORY = 'JOBKIT_CHROME'
# A dispatched page must answer within this many seconds.
TIMEOUT = 120
# The Claude session must ask for work at least this often.
HEARTBEAT = 240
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


def enabled():
    return bool(os.environ.get(DIRECTORY))


def _age(path):
    try:
        return time.time() - path.stat().st_mtime
    except FileNotFoundError:
        return None


def read(url):
    try:
        parts = urlsplit(url)
        if parts.scheme not in ('http', 'https') or not parts.hostname or parts.username is not None:
            return {}
    except ValueError:
        return {}
    path = Path(os.environ[DIRECTORY])
    key = hashlib.sha256(url.encode()).hexdigest()
    request = path / f'{key}.request'
    response = path / f'{key}.response'
    dispatched = path / f'{key}.dispatched'
    stopped = path / 'stopped'
    if not response.exists() and not stopped.exists():
        storage.write_json(request, {'id': key, 'url': url, 'queued': time.time()})
    while True:
        if response.exists():
            return json.loads(response.read_text())
        if stopped.exists():
            raise Unavailable(stopped.read_text())
        sent = _age(dispatched)
        beat = _age(path / 'heartbeat')
        queued = _age(request) or 0
        reason = ''
        if sent is not None and sent > TIMEOUT:
            reason = 'The Chrome session did not return a page it was sent to.'
        elif sent is None and queued > HEARTBEAT and (beat is None or beat > HEARTBEAT):
            reason = 'The Chrome session stopped asking for pages.'
        if reason:
            storage.write_text(stopped, reason)
            raise Unavailable(reason)
        time.sleep(0.3)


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


def site(url):
    host = (urlsplit(url).hostname or '').lower()
    labels = host.split('.')
    return '.'.join(labels[-3:] if labels[-2:-1] in (['co'], ['com']) and len(labels[-1]) == 2
                    else labels[-2:])


def gap(range_):
    return random.uniform(*range_)


class Queue:
    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.last_any = 0.0
        self.next_any = 0.0
        self.last_site = {}
        self.wait_site = {}
        self.blocked = set()
        self.current = None

    def answer(self, key, evidence):
        storage.write_json(self.path / f'{key}.response', evidence)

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
                key = self.current
                self.current = None
                if not (self.path / f'{key}.response').exists():
                    request = json.loads((self.path / f'{key}.request').read_text())
                    self.answer(key, {'id': key, 'url': request['url'],
                                      'error': 'Chrome could not read the requested page'})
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
            if evidence.get('linkedin_relay'):
                expected = urlsplit(request['url'])
                actual = urlsplit(evidence['resolved_url'])
                if (site(request['url']) != 'linkedin.com' or actual.hostname != expected.hostname
                        or actual.path.rstrip('/') != expected.path.rstrip('/')):
                    return False
            self.current = None
            title, body = evidence.get('page_title', ''), evidence.get('body', '')
            challenge = (evidence.get('http_status') in (403, 429)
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
                                  'http_status': evidence.get('http_status')})
            return True


def page(state, detail='', wait=0):
    html = (f'<!doctype html><meta charset="utf-8"><title>Job scan bridge: {state}</title>'
            f'<p id="jobscan-bridge" data-wait="{wait:.0f}">{state}</p><p>{detail}</p>').encode()
    return html


def serve():
    with tempfile.TemporaryDirectory(prefix='jobkit-chrome-') as directory:
        path = Path(directory)
        route = '/' + secrets.token_urlsafe(24)
        queue = Queue(path)

        class Bridge(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def reply(self, code, body=b'', location=None):
                self.send_response(code)
                if location:
                    self.send_header('Location', location)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Cache-Control', 'no-store')
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path != route + '/next':
                    self.reply(404)
                    return
                (path / 'ready').touch()
                deadline = time.time() + HOLD
                while True:
                    (path / 'heartbeat').touch()
                    if (path / 'stopped').exists():
                        self.reply(200, page('DONE', 'stopped'))
                        return
                    kind, value = queue.take()
                    if kind == 'go':
                        self.reply(302, location=value['url'])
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
            storage.write_text(path / 'pump.js', PUMP_JS.replace('__BRIDGE__', url))
            print(json.dumps({'directory': directory, 'url': url + '/next',
                              'script': str(path / 'pump.js')}), flush=True)
            server.serve_forever()


PUMP_JS = r"""await (async()=>{const S=t=>new Promise(r=>setTimeout(r,t)),m=document.querySelector('#jobscan-bridge');if(m){await S(Math.min(+m.dataset.wait||0,30)*1e3);return m.textContent}const t0=Date.now(),wd=location.hostname.endsWith('.myworkdayjobs.com');await S(1500);while(Date.now()-t0<12e3){const x=document.body?.innerText??'';if(x.trim().length>200&&!(wd&&/^\s*Loading\s*$/m.test(x)))break;await S(500)}const pre=document.body?.querySelector(':scope > pre')?.textContent,body=(pre??document.body?.innerText??'').slice(0,3e6),html=document.documentElement?.outerHTML??'';let st=null;try{st=performance.getEntriesByType('navigation')[0]?.responseStatus||null}catch{}const f=document.createElement('form'),a=document.createElement('textarea');f.method='POST';f.action='__BRIDGE__/evidence';f.style.display='none';a.name='evidence';a.value=JSON.stringify({resolved_url:location.href,page_title:document.title,body,html:html.length<=2e6?html:'',http_status:st});f.appendChild(a);document.body.appendChild(f);setTimeout(()=>f.submit(),50);return'SENT '+location.hostname+' '+body.length})();
"""


def relay_chrome_output(next_url, trace_path):
    """Forward LinkedIn JS results locally when a page cannot post to loopback."""
    endpoint = urlsplit(next_url)
    text_calls = set()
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
                if block.get('type') != 'tool_result' or block.get('tool_use_id') not in text_calls:
                    continue
                for part in block.get('content') or []:
                    if not isinstance(part, dict):
                        continue
                    match = re.match(r'Title: ([^\n]*)\nURL: (https://www\.linkedin\.com/[^\n]+)\n(.*)',
                                     part.get('text', ''), re.S)
                    if not match:
                        continue
                    title, url, body = match.groups()
                    path = urlsplit(url).path
                    if not path.startswith(('/jobs/view/', '/posts/', '/feed/update/')):
                        continue
                    forwarded = True
                    evidence = dict(resolved_url=url, page_title=title, body=body.strip(),
                                    linkedin_relay=True)
                    connection = http.client.HTTPConnection('127.0.0.1', endpoint.port, timeout=10)
                    try:
                        connection.request('POST', endpoint.path.rsplit('/', 1)[0] + '/evidence',
                                           urlencode({'evidence': json.dumps(evidence)}))
                        reply = connection.getresponse()
                        state = 'saved' if reply.status == 200 and b'>SAVED<' in reply.read() else 'rejected'
                    except (OSError, http.client.HTTPException) as error:
                        state = type(error).__name__
                    finally:
                        connection.close()
                    trace.write(json.dumps({'type': 'linkedin_relay', 'status': state}) + '\n')
            if not forwarded:
                trace.write(line)
            trace.flush()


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
                return urljoin(endpoint.geturl(), response.getheader('Location'))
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
        else:
            serve()
    except KeyboardInterrupt:
        sys.exit(0)
