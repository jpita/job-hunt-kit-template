"""A Chrome session never hangs on a page and never leaves a tab or a process behind."""
import hashlib
import io
import json
import os
import pathlib
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

SCAN = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCAN))

import chrome_bridge
import chrome_tabs
import run_limited

BLOCKED = '[BLOCKED: Cookie/query string data]'
NODE = shutil.which('node')
# Runs a page script against a small fake page, then renders the result the way the
# Chrome tool does: one JSON array, a blocked part for "=" with ";" or "&", a 50 KB limit.
HARNESS = r'''
const fs = require('fs');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const page = input.page;
const anchors = page.links.map(link => ({href: link.href, innerText: link.text, getAttribute: () => link.href}));
const document = {
  title: page.title,
  body: {innerText: page.body, querySelector: () => null},
  documentElement: {innerHTML: ''},
  querySelector: () => null,
  querySelectorAll: selector => selector === 'a[href]' ? anchors
    : selector.includes('ld+json') ? page.json_ld.map(text => ({textContent: text})) : [],
};
const location = new URL(page.url);
const performance = {getEntriesByType: () => [{responseStatus: 200}]};
const expression = input.script.trim().replace(/^await\s+/, '').replace(/;$/, '');
const run = new Function('document', 'location', 'performance', 'setTimeout', 'return ' + expression);
run(document, location, performance, callback => setImmediate(callback)).then(parts => {
  const shown = parts.map(part => part.includes('=') && (part.includes(';') || part.includes('&'))
    ? '[BLOCKED: Cookie/query string data]' : part);
  let text = JSON.stringify(shown, null, 2);
  if (Buffer.byteLength(text) > 51200) text = text.slice(0, 51200) + ' [OUTPUT TRUNCATED: Exceeded 50KB limit]';
  process.stdout.write(JSON.stringify({text, longest: Math.max(...parts.map(part => part.length))}));
});
'''
SESSION = '''
import os, sys, time
from pathlib import Path
sys.path.insert(0, {scan!r})
import chrome_tabs
bridge, scratch, manner = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
chrome_tabs.add_session(os.getpid(), bridge, scratch)
tabs = chrome_tabs.Tabs()
tabs.chrome = 4242
tabs.note(7001, 'https://jobs.example/p/1')
(bridge / 'ready').touch()
while True:
    if manner == 'polite' and (bridge / 'stopped').exists():
        tabs.forget(7001)
        (bridge / 'closed-own-tab').touch()
        sys.exit(0)
    time.sleep(0.05)
'''
# A scan that opens a session and ends without a stop call. The pump is a stand-in that
# waits for the 'finished' file, which is how a real session learns that it must close.
OWNER = '''
import subprocess, sys
sys.path.insert(0, {scan!r})
import chrome_bridge
PUMP = """
import pathlib, sys, time
for _ in range(600):
    if (pathlib.Path(sys.argv[1]) / 'finished').exists():
        pathlib.Path(sys.argv[2]).write_text('told to finish')
        break
    time.sleep(0.05)
"""
start = subprocess.Popen
def popen(command, *arguments, **options):
    if command[0] == '/bin/bash':
        command = [sys.executable, '-c', PUMP, command[2], sys.argv[1]]
    return start(command, *arguments, **options)
subprocess.Popen = popen
chrome_bridge.ensure_pages()
print(chrome_bridge._OWNED['scratch'], flush=True)
'''
STEP = '''
import subprocess, sys, time
subprocess.Popen([sys.executable, *sys.argv[1:]], start_new_session=True)
time.sleep(600)
'''


def result_line(call, text, error=False):
    block = {'type': 'tool_result', 'tool_use_id': call, 'is_error': error,
             'content': [{'type': 'text', 'text': text},
                         {'type': 'text', 'text': '\n\nTab Context:\n- Executed on tabId: 7001\n'}]}
    return json.dumps({'type': 'user', 'message': {'content': [block]}}) + '\n'


def picture_line(call, data='QUJD'):
    block = {'type': 'tool_result', 'tool_use_id': call, 'is_error': False,
             'content': [{'type': 'text', 'text': 'Successfully captured screenshot (940x661, jpeg)'},
                         {'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/jpeg', 'data': data}}]}
    return json.dumps({'type': 'user', 'message': {'content': [block]}}) + '\n'


def call_line(call, name, **arguments):
    block = {'type': 'tool_use', 'id': call, 'name': 'mcp__claude-in-chrome__' + name, 'input': arguments}
    return json.dumps({'type': 'assistant', 'message': {'content': [block]}}) + '\n'


def parts_text(evidence, width=40):
    text = json.dumps(evidence)
    return json.dumps([text[i:i + width] for i in range(0, len(text), width)], indent=2)


class Profile(unittest.TestCase):
    """Each test gets its own state folder, so the ledger is never the real one."""

    def setUp(self):
        self.root = pathlib.Path(tempfile.mkdtemp(prefix='jobkit-sessions-'))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        patch = mock.patch.dict(os.environ, {'JOBKIT_ME': str(self.root / 'me')})
        patch.start()
        self.addCleanup(patch.stop)

    def chrome(self, now_open, pid=4242):
        """Stand in for Chrome: the open tabs, and a record of every close."""
        self.closed = []

        def close(tabs):
            self.closed.extend(tabs)
            return set(tabs)

        for name, value in (('open_tabs', lambda: now_open), ('close_tabs', close), ('chrome_pid', lambda: pid)):
            patch = mock.patch.object(chrome_tabs, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def entry(self, tab, owner, hosts=('jobs.example',), chrome=4242):
        chrome_tabs._edit(lambda data: data['tabs'].update(
            {str(tab): dict(owner=owner, hosts=list(hosts), chrome=chrome, seen=time.time())}))

    def dead_pid(self):
        process = subprocess.Popen([sys.executable, '-c', 'pass'])
        process.wait()
        return process.pid


@unittest.skipUnless(NODE, 'the page script tests need node')
class PageScriptTests(unittest.TestCase):
    def render(self, script, page):
        result = subprocess.run([NODE, '-e', HARNESS], input=json.dumps({'script': script, 'page': page}),
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def page(self, **changes):
        page = dict(url='https://jobs.example/p/1?utm=x', title='QA Engineer',
                    body='Senior QA Engineer. ' * 20, links=[], json_ld=[])
        page.update(changes)
        return page

    def test_cookie_and_query_text_is_not_blocked(self):
        body = ('Pay: base=100; bonus=20 & equity. Apply at https://jobs.example/apply?a=1&b=2. ' * 40)
        links = [{'href': 'https://jobs.example/apply?source=a&ref=b', 'text': 'Apply = now; today'}]
        ld = [json.dumps({'@type': 'JobPosting', 'description': '<p style="a:b;c=d">Role &amp; team</p>'})]
        shown = self.render(chrome_bridge.PUMP_JS, self.page(body=body, links=links, json_ld=ld))
        self.assertNotIn(BLOCKED, shown['text'])
        self.assertLessEqual(shown['longest'], 900)
        evidence = chrome_bridge.page_parts(shown['text'])
        self.assertEqual(evidence['body'], body.replace('?a=1&b=2.', ''))
        self.assertEqual(evidence['links'], [{'href': 'https://jobs.example/apply', 'text': 'Apply = now; today'}])
        self.assertEqual(json.loads(evidence['json_ld'][0])['description'], '<p style="a:b;c=d">Role &amp; team</p>')
        self.assertEqual(evidence['resolved_url'], 'https://jobs.example/p/1')
        self.assertEqual(evidence['http_status'], 200)
        self.assertNotIn('truncated', evidence)

    def test_a_large_page_stays_under_the_result_limit(self):
        body = 'Line with "quotes" and a = b; c.\n' * 9000
        links = [{'href': f'https://careers.example/job/{n}/apply/', 'text': f'Role number {n}'} for n in range(900)]
        ld = [json.dumps({'@type': 'JobPosting', 'description': 'x' * 20000}), json.dumps({'n': 'y' * 40000})]
        shown = self.render(chrome_bridge.PUMP_JS, self.page(body=body, links=links, json_ld=ld))
        self.assertNotIn('OUTPUT TRUNCATED', shown['text'])
        self.assertLess(len(shown['text'].encode()), 45000)
        evidence = chrome_bridge.page_parts(shown['text'])
        self.assertTrue(evidence['truncated'])
        self.assertEqual(evidence['links_total'], 900)
        self.assertGreaterEqual(len(evidence['body']), 12000)
        self.assertTrue(body.startswith(evidence['body']))

    def test_a_listing_page_keeps_its_links_and_gives_up_body_text_first(self):
        body = 'Open roles at the example company, one line per role.\n' * 800
        links = [{'href': f'https://careers.example/job/{n}', 'text': f'Role number {n}'} for n in range(300)]
        links += links[:50]
        shown = self.render(chrome_bridge.PUMP_JS, self.page(body=body, links=links))
        self.assertNotIn('OUTPUT TRUNCATED', shown['text'])
        evidence = chrome_bridge.page_parts(shown['text'])
        self.assertEqual(len(evidence['links']), 300)
        self.assertEqual(evidence['links_total'], 300)
        self.assertTrue(evidence['truncated'])
        self.assertGreaterEqual(len(evidence['body']), 12000)
        self.assertLess(len(evidence['body']), len(body))

    def test_a_cut_of_links_is_flagged_with_the_full_count(self):
        links = [{'href': f'https://careers.example/job/{n}/a-long-path-for-the-role/{n}', 'text': f'Role number {n} ' * 6}
                 for n in range(450)]
        shown = self.render(chrome_bridge.PUMP_JS, self.page(links=links))
        evidence = chrome_bridge.page_parts(shown['text'])
        self.assertTrue(evidence['truncated'])
        self.assertEqual(evidence['links_total'], 450)
        self.assertLess(len(evidence['links']), 450)
        self.assertEqual(evidence['body'], self.page()['body'])

    def test_google_results_are_not_blocked(self):
        links = [{'href': '/url?q=https://jobs.lever.co/example/abc&sa=U&ved=1', 'text': 'x'}]
        page = self.page(url='https://www.google.com/search?q=qa&num=20', links=links, body='results')
        shown = self.render(chrome_bridge.DISCOVERY_JS, page)
        self.assertNotIn(BLOCKED, shown['text'])
        evidence = chrome_bridge.page_parts(shown['text'])
        self.assertEqual(evidence['google_links'], ['https://jobs.lever.co/example/abc'])


class RelayTests(Profile):
    def relay(self, lines):
        self.chrome({7001: 'https://jobs.example/p/1'})
        sent = []
        trace = self.root / 'trace.jsonl'
        with mock.patch.object(chrome_bridge, 'post_evidence', lambda _endpoint, evidence: sent.append(evidence) or 'saved'), \
             mock.patch.object(sys, 'stdin', io.StringIO(''.join(lines))):
            chrome_bridge.relay_chrome_output('http://127.0.0.1:1/route/next', str(trace))
        return sent, [json.loads(line) for line in trace.read_text().splitlines() if line.startswith('{')]

    def test_a_blocked_result_fails_the_page_at_once(self):
        text = json.dumps(['{"resolved_url":"https://jobs.example/p/1","body":"a', BLOCKED, 'z"}'], indent=2)
        sent, trace = self.relay([call_line('c1', 'javascript_tool', tabId=7001), result_line('c1', text)])
        self.assertEqual(sent, [{'relay_error': 'Chrome blocked part of the page result'}])
        self.assertIn({'type': 'page_relay', 'status': 'saved', 'error': 'Chrome blocked part of the page result'}, trace)

    def test_a_result_cut_at_the_size_limit_fails_the_page_at_once(self):
        text = '[\n  "{\\"resolved_url\\":\\"https://jobs.example/\\",\\"body\\":\\"aaa [OUTPUT TRUNCATED: Exceeded 50KB limit]'
        sent, _ = self.relay([call_line('c1', 'javascript_tool', tabId=7001), result_line('c1', text)])
        self.assertEqual(sent, [{'relay_error': 'Chrome cut the page result at its size limit'}])

    def test_a_screenshot_goes_to_the_bridge_with_the_page_the_session_opened(self):
        sent, trace = self.relay([call_line('c1', 'navigate', url='https://jobs.example/p/1', tabId=7001),
                                  call_line('c2', 'computer', action='screenshot', tabId=7001), picture_line('c2')])
        self.assertEqual(sent, [{'screenshot': 'QUJD', 'media_type': 'image/jpeg',
                                 'requested_url': 'https://jobs.example/p/1'}])
        self.assertIn({'type': 'screenshot_relay', 'status': 'saved'}, trace)
        self.assertFalse(any('QUJD' in json.dumps(event) for event in trace))

    def test_a_screenshot_nobody_asked_for_is_not_kept_in_the_trace(self):
        self.chrome({7001: 'https://jobs.example/p/1'})
        trace = self.root / 'trace.jsonl'
        lines = [call_line('c2', 'computer', action='screenshot', tabId=7001), picture_line('c2')]
        with mock.patch.object(chrome_bridge, 'post_evidence', return_value='rejected'), \
                mock.patch.object(sys, 'stdin', io.StringIO(''.join(lines))):
            chrome_bridge.relay_chrome_output('http://127.0.0.1:1/route/next', str(trace))
        self.assertNotIn('QUJD', trace.read_text())
        self.assertIn('"rejected"', trace.read_text())

    def test_a_good_result_is_saved_and_other_script_results_are_ignored(self):
        evidence = {'resolved_url': 'https://jobs.example/p/1', 'page_title': 'Role', 'body': 'a=b; c&d'}
        sent, _ = self.relay([
            call_line('c0', 'javascript_tool', tabId=7001), result_line('c0', 'true'),
            call_line('c1', 'javascript_tool', tabId=7001), result_line('c1', parts_text(evidence)),
            call_line('c2', 'javascript_tool', tabId=7001), result_line('c2', 'Repeat the identical call', error=True),
        ])
        self.assertEqual(sent, [evidence])

    def test_a_script_of_the_session_itself_does_not_fail_the_page(self):
        own = '[...document.querySelectorAll("[role=menuitem]")].map(i => i.innerText)'
        evidence = {'resolved_url': 'https://www.linkedin.com/feed/', 'page_title': 'Feed', 'linkedin_items': []}
        listed = json.dumps([['Save', 705, 479], ['Embed this post', 705, 575]])
        sent, _ = self.relay([
            call_line('c1', 'javascript_tool', action='javascript_exec', text=own, tabId=7001), result_line('c1', listed),
            call_line('b1', 'browser_batch', actions=[{'name': 'javascript_tool', 'input': {
                'action': 'javascript_exec', 'text': own, 'tabId': 7001}}]),
            result_line('b1', '[javascript_tool:javascript_exec] ' + listed),
            call_line('c2', 'javascript_tool', action='javascript_exec', text=chrome_bridge.DISCOVERY_JS, tabId=7001),
            result_line('c2', parts_text(evidence))])
        self.assertEqual(sent, [evidence])

    def test_a_bad_result_of_the_page_script_still_fails_the_page(self):
        for script in (chrome_bridge.PUMP_JS, chrome_bridge.DISCOVERY_JS):
            sent, _ = self.relay([call_line('c1', 'javascript_tool', action='javascript_exec', text=script, tabId=7001),
                                  result_line('c1', '[["Save", 705]]')])
            self.assertEqual(sent, [{'relay_error': 'Chrome returned an unreadable page result'}])

    def test_a_redirect_host_is_recorded_from_the_tab_list_when_the_result_is_unreadable(self):
        context = ('\n\nTab Context:\n- Executed on tabId: 7001\n- Available tabs:\n'
                   '  \u2022 tabId 7001: "Careers | Example" ("https://careers.example/")\n'
                   '  \u2022 tabId 9: "Mail" ("https://mail.example/")\n')
        block = {'type': 'tool_result', 'tool_use_id': 'c1', 'content': [
            {'type': 'text', 'text': json.dumps([BLOCKED])}, {'type': 'text', 'text': context}]}
        line = json.dumps({'type': 'user', 'message': {'content': [block]}}) + '\n'
        with mock.patch.object(chrome_tabs.Tabs, 'close_left', lambda self: {}):
            sent, _ = self.relay([call_line('n1', 'navigate', url='https://boards.example/jobs/1', tabId=7001),
                                  call_line('c1', 'javascript_tool', tabId=7001), line])
            self.assertEqual(chrome_tabs.load()['tabs']['7001']['hosts'], ['careers.example'])
        self.assertEqual(sent[0]['relay_error'], 'Chrome blocked part of the page result')

    def test_each_result_names_the_page_the_session_had_open(self):
        evidence = {'resolved_url': 'https://jobs.example/p/1', 'page_title': 'Role', 'body': 'text'}
        batch = call_line('b1', 'browser_batch', actions=[
            {'name': 'navigate', 'input': {'url': 'https://jobs.example/p/2', 'tabId': 7001}},
            {'name': 'javascript_tool', 'input': {'tabId': 7001}}])
        sent, _ = self.relay([
            call_line('n1', 'navigate', url='https://jobs.example/p/1', tabId=7001), result_line('n1', 'Navigated'),
            call_line('c1', 'javascript_tool', tabId=7001), result_line('c1', parts_text(evidence)),
            batch, result_line('b1', '[javascript_tool:javascript_exec] ' + json.dumps([BLOCKED])),
        ])
        self.assertEqual(sent, [dict(evidence, requested_url='https://jobs.example/p/1'),
                                {'relay_error': 'Chrome blocked part of the page result',
                                 'requested_url': 'https://jobs.example/p/2'}])

    def test_a_batched_call_is_read_like_a_single_call(self):
        evidence = {'resolved_url': 'https://jobs.example/p/1', 'page_title': 'Role', 'body': 'text'}
        block = {'type': 'tool_result', 'tool_use_id': 'b1', 'content': [
            {'type': 'text', 'text': '[navigate] Navigated to https://jobs.example/p/1'},
            {'type': 'text', 'text': '[javascript_tool:javascript_exec] ' + parts_text(evidence)},
            {'type': 'text', 'text': '\n\nTab Context:\n- Executed on tabId: 7001\n'}]}
        batch = json.dumps({'type': 'user', 'message': {'content': [block]}}) + '\n'
        with mock.patch.object(chrome_tabs.Tabs, 'close_left', lambda self: {}):
            sent, _ = self.relay([call_line('b1', 'browser_batch', actions=[]), batch])
            self.assertEqual(sent, [evidence])
            self.assertEqual(chrome_tabs.load()['tabs']['7001']['hosts'], ['jobs.example'])
            moved = dict(evidence, resolved_url='https://careers.example/')
            self.relay([call_line('c1', 'javascript_tool', tabId=7001), result_line('c1', parts_text(moved))])
            self.assertEqual(chrome_tabs.load()['tabs']['7001']['hosts'], ['careers.example'])
            blocked = batch.replace(json.dumps(parts_text(evidence))[1:-1], json.dumps(json.dumps([BLOCKED]))[1:-1])
            sent, _ = self.relay([call_line('b1', 'browser_batch', actions=[]), blocked])
        self.assertEqual(sent, [{'relay_error': 'Chrome blocked part of the page result'}])

    def test_the_tab_is_recorded_while_open_and_forgotten_when_the_session_closes_it(self):
        lines = [call_line('n1', 'navigate', url='https://boards.example/job/1'),
                 result_line('n1', 'Navigated to https://careers.example/')]
        with mock.patch.object(chrome_tabs.Tabs, 'close_left', lambda self: {}):
            self.relay(lines)
        entry = chrome_tabs.load()['tabs']['7001']
        self.assertEqual(entry['hosts'], ['boards.example', 'careers.example'])
        self.assertEqual(entry['owner'], os.getpid())
        self.relay(lines + [call_line('x1', 'tabs_close_mcp', tabId=7001), result_line('x1', 'Closed tab 7001.')])
        self.assertEqual(chrome_tabs.load()['tabs'], {})
        self.assertEqual(self.closed, [])

    def test_a_session_that_ends_without_closing_its_tab_has_it_closed(self):
        _, trace = self.relay([call_line('n1', 'navigate', url='https://jobs.example/p/1'),
                               result_line('n1', 'Navigated to https://jobs.example/p/1')])
        self.assertEqual(self.closed, [7001])
        self.assertEqual(chrome_tabs.load()['tabs'], {})
        self.assertEqual(trace[-1]['closed'], ['7001'])


class AskAheadTests(unittest.TestCase):
    """A page asked ahead is loaded before a reader waits for it."""
    FIRST, NEXT = 'https://jobs.lever.co/example/1', 'https://boards.example/jobs/2'

    def session(self, mode='pages'):
        directory = tempfile.mkdtemp(prefix='jobkit-ask-')
        self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        env = mock.patch.dict(os.environ, {chrome_bridge.DIRECTORY: directory, chrome_bridge.MODE: mode})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('JOBKIT_PAGE_FIXTURE', None)
        return pathlib.Path(directory)

    def request(self, path, url):
        return json.loads(next(file for file in path.glob('*.request')
                               if json.loads(file.read_text())['url'] == url).read_text())

    def test_a_page_is_queued_once_and_only_in_an_open_page_session(self):
        path = self.session()
        self.assertTrue(chrome_bridge.ask(self.FIRST))
        self.assertFalse(chrome_bridge.ask(self.FIRST))
        self.assertFalse(chrome_bridge.ask('file:///etc/hosts'))
        self.assertEqual(len(list(path.glob('*.request'))), 1)
        (path / 'stopped').write_text('The scan step was stopped.')
        self.assertFalse(chrome_bridge.ask(self.NEXT))
        self.assertFalse(chrome_bridge.ask(self.NEXT) or list(self.session('discovery').glob('*.request')))
        with mock.patch.dict(os.environ, {'JOBKIT_PAGE_FIXTURE': 'fixture.json'}):
            self.assertFalse(chrome_bridge.ask(self.NEXT))
        os.environ.pop(chrome_bridge.DIRECTORY)
        self.assertFalse(chrome_bridge.ask(self.NEXT))

    def test_the_pages_load_in_the_order_they_were_asked(self):
        path = self.session()
        chrome_bridge.ask(self.FIRST)
        time.sleep(0.01)
        chrome_bridge.ask(self.NEXT)
        queued = self.request(path, self.FIRST)
        reader = threading.Thread(target=lambda: chrome_bridge.read(self.FIRST), daemon=True)
        reader.start()
        time.sleep(0.5)
        self.assertEqual(self.request(path, self.FIRST), queued)
        queue = chrome_bridge.Queue(path)
        kind, item = queue.take()
        self.assertEqual((kind, item['url']), ('go', self.FIRST))
        queue.answer(item['id'], {'id': item['id'], 'url': self.FIRST, 'resolved_url': self.FIRST, 'body': 'page'})
        reader.join(timeout=5)
        self.assertFalse(reader.is_alive())

    def test_a_screenshot_request_is_apart_from_the_page_read_of_the_same_page(self):
        path = self.session()
        self.assertTrue(chrome_bridge.ask(self.FIRST))
        key = chrome_bridge.ask_shot(self.FIRST)
        self.assertTrue(key)
        self.assertIsNone(chrome_bridge.ask_shot(self.FIRST))
        requests = [json.loads(file.read_text()) for file in path.glob('*.request')]
        self.assertEqual(sorted(bool(item.get('shot')) for item in requests), [False, True])
        self.assertEqual({item['url'] for item in requests}, {self.FIRST})
        self.assertIsNone(chrome_bridge.shot(key))
        (path / 'stopped').write_text('The scan step was stopped.')
        self.assertEqual(chrome_bridge.shot(key), {'error': 'The scan step was stopped.'})
        self.assertIsNone(chrome_bridge.ask_shot(self.NEXT))
        (path / f'{key}.response').write_text(json.dumps({'id': key, 'screenshot': 'QUJD'}))
        self.assertEqual(chrome_bridge.shot(key)['screenshot'], 'QUJD')
        os.environ.pop(chrome_bridge.DIRECTORY)
        self.assertEqual(chrome_bridge.shot(key), {'error': chrome_bridge.GONE})

    def test_a_reader_takes_the_result_of_a_page_that_was_asked_ahead(self):
        path = self.session()
        chrome_bridge.ask(self.NEXT)
        queue = chrome_bridge.Queue(path)
        item = queue.take()[1]
        queue.answer(item['id'], {'id': item['id'], 'url': self.NEXT, 'resolved_url': self.NEXT, 'body': 'page'})
        started = time.monotonic()
        self.assertEqual(chrome_bridge.read(self.NEXT)['body'], 'page')
        self.assertLess(time.monotonic() - started, 1)

    def test_a_second_try_loads_the_page_again_and_not_the_saved_failure(self):
        path = self.session()
        chrome_bridge.ask(self.NEXT)
        queue = chrome_bridge.Queue(path)
        item = queue.take()[1]
        queue.answer(item['id'], {'id': item['id'], 'url': self.NEXT, 'error': 'timed out'})
        chrome_bridge.read_again(self.NEXT)
        self.assertTrue(chrome_bridge.ask(self.NEXT))
        queue = chrome_bridge.Queue(path)
        item = queue.take()[1]
        self.assertEqual(item['url'], self.NEXT)
        queue.answer(item['id'], {'id': item['id'], 'url': self.NEXT, 'resolved_url': self.NEXT, 'body': 'page'})
        self.assertEqual(chrome_bridge.read(self.NEXT)['body'], 'page')


class QueueTests(unittest.TestCase):
    def queue(self, url='https://jobs.lever.co/example/1'):
        directory = tempfile.mkdtemp(prefix='jobkit-queue-')
        self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        path = pathlib.Path(directory)
        (path / 'key.request').write_text(json.dumps({'id': 'key', 'url': url, 'queued': 1}))
        queue = chrome_bridge.Queue(path)
        return path, queue

    def test_a_page_with_no_result_is_answered_and_the_queue_moves_on(self):
        path, queue = self.queue()
        (path / 'two.request').write_text(json.dumps({'id': 'two', 'url': 'https://other.example/2', 'queued': 2}))
        self.assertEqual(queue.take()[0], 'go')
        self.assertEqual(queue.take()[0], 'wait')
        self.assertFalse((path / 'key.response').exists())
        queue.reply_due = time.monotonic() - 1
        queue.last_any = 0
        kind, item = queue.take()
        self.assertEqual(json.loads((path / 'key.response').read_text())['error'],
                         'Chrome returned no result for this page')
        self.assertEqual((kind, item['id']), ('go', 'two'))

    def test_a_screenshot_request_ends_with_the_picture_of_its_page(self):
        path, queue = self.queue()
        (path / 'key.request').write_text(json.dumps({'id': 'key', 'url': 'https://jobs.lever.co/example/1',
                                                      'queued': 1, 'shot': True}))
        kind, item = queue.take()
        self.assertEqual((kind, item['shot']), ('go', True))
        text = {'resolved_url': 'https://jobs.lever.co/example', 'page_title': 'All jobs', 'body': 'list',
                'http_status': 200}
        self.assertTrue(queue.receive(dict(text)))
        self.assertTrue(queue.receive({'relay_error': 'cut'}))
        self.assertFalse((path / 'key.response').exists())
        self.assertFalse(queue.receive({'screenshot': 'QUJD', 'requested_url': 'https://old.example/9'}))
        self.assertEqual(queue.current, 'key')
        self.assertTrue(queue.receive({'screenshot': 'QUJD', 'media_type': 'image/jpeg',
                                       'requested_url': 'https://jobs.lever.co/example/1'}))
        saved = json.loads((path / 'key.response').read_text())
        self.assertEqual((saved['screenshot'], saved['resolved_url'], saved['page_title'], saved['http_status']),
                         ('QUJD', 'https://jobs.lever.co/example', 'All jobs', 200))
        self.assertNotIn('body', saved)
        self.assertRegex(saved['taken_at'], r'^20\d\d-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d{4}$')
        self.assertIsNone(queue.current)

    def test_a_screenshot_request_with_no_picture_is_answered_and_the_queue_moves_on(self):
        path, queue = self.queue()
        (path / 'key.request').write_text(json.dumps({'id': 'key', 'url': 'https://jobs.lever.co/example/1',
                                                      'queued': 1, 'shot': True}))
        queue.take()
        self.assertTrue(queue.receive({'resolved_url': 'https://jobs.lever.co/example/1', 'body': 'text'}))
        queue.reply_due = time.monotonic() - 1
        self.assertEqual(queue.take()[0], 'idle')
        self.assertEqual(json.loads((path / 'key.response').read_text())['error'],
                         'Chrome returned no result for this page')
        self.assertEqual(queue.shot_page, {})

    def test_a_picture_is_not_the_result_of_a_page_read(self):
        path, queue = self.queue()
        queue.take()
        self.assertFalse(queue.receive({'screenshot': 'QUJD', 'requested_url': 'https://jobs.lever.co/example/1'}))
        self.assertEqual(queue.current, 'key')
        self.assertFalse((path / 'key.response').exists())

    def test_the_session_is_told_which_page_needs_a_screenshot(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        marked = []

        class Bridge(BaseHTTPRequestHandler):
            def log_message(self, *_arguments):
                pass

            def do_GET(self):
                self.send_response(302)
                self.send_header('Location', 'https://jobs.example/p/1')
                if marked:
                    self.send_header(chrome_bridge.SHOT_HEADER, '1')
                self.send_header('Content-Length', '0')
                self.end_headers()

        with ThreadingHTTPServer(('127.0.0.1', 0), Bridge) as server, mock.patch.object(chrome_bridge.time, 'sleep'):
            threading.Thread(target=server.serve_forever, daemon=True).start()
            address = f'http://127.0.0.1:{server.server_port}/route/next'
            self.assertEqual(chrome_bridge.next_page(address), 'https://jobs.example/p/1')
            marked.append(True)
            self.assertEqual(chrome_bridge.next_page(address), 'https://jobs.example/p/1\nSCREENSHOT')
            server.shutdown()
        pump = (pathlib.Path(chrome_bridge.__file__).parent / 'chrome_pump.sh').read_text()
        self.assertIn('the word SCREENSHOT', pump)

    def test_the_session_is_told_to_read_a_page_that_redirects_to_another_site(self):
        pump = (pathlib.Path(chrome_bridge.__file__).parent / 'chrome_pump.sh').read_text()
        self.assertIn('A redirect to another site is not a page error. Run the script on the page where the tab ends.', pump)

    def test_the_wait_for_a_result_is_short(self):
        self.assertLessEqual(chrome_bridge.REPLY_GRACE, 30)
        self.assertLess(chrome_bridge.REPLY_GRACE, chrome_bridge.TIMEOUT)

    def test_a_late_result_of_another_page_is_not_saved_under_this_page(self):
        path, queue = self.queue()
        queue.take()
        late = {'resolved_url': 'https://old.example/9', 'page_title': 'Old', 'body': 'old text',
                'requested_url': 'https://old.example/9'}
        self.assertFalse(queue.receive(dict(late)))
        self.assertFalse(queue.receive({'relay_error': 'cut', 'requested_url': 'https://old.example/9'}))
        self.assertFalse((path / 'key.response').exists())
        self.assertEqual(queue.current, 'key')
        mine = dict(late, requested_url='https://JOBS.lever.co/example/1/')
        self.assertTrue(queue.receive(mine))
        saved = json.loads((path / 'key.response').read_text())
        self.assertEqual(saved['body'], 'old text')
        self.assertNotIn('requested_url', saved)

    def test_a_relay_error_answers_the_page(self):
        path, queue = self.queue()
        self.assertFalse(queue.receive({'relay_error': 'no page is open'}))
        queue.take()
        self.assertTrue(queue.receive({'relay_error': 'Chrome blocked part of the page result'}))
        saved = json.loads((path / 'key.response').read_text())
        self.assertEqual(saved['error'], 'Chrome blocked part of the page result')
        self.assertNotIn('blocked', saved)
        self.assertIsNone(queue.current)
        self.assertEqual(queue.blocked, set())


class BridgeTests(unittest.TestCase):
    """The real bridge process over HTTP, with this test in the place of the Chrome session."""

    def get(self, url):
        class Stay(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *_):
                return None
        try:
            with urllib.request.build_opener(Stay).open(url, timeout=15) as reply:
                return reply.status, reply.read().decode()
        except urllib.error.HTTPError as reply:
            return reply.code, reply.headers.get('Location', '')

    def test_an_unreadable_page_is_answered_in_seconds_and_a_stop_ends_the_session(self):
        scratch = tempfile.mkdtemp(prefix='jobkit-bridge-')
        self.addCleanup(shutil.rmtree, scratch, ignore_errors=True)
        bridge = subprocess.Popen([sys.executable, '-B', str(SCAN / 'chrome_bridge.py')], stdout=subprocess.PIPE,
                                  text=True, env=dict(os.environ, TMPDIR=scratch))
        self.addCleanup(bridge.stdout.close)
        self.addCleanup(bridge.wait)
        self.addCleanup(bridge.kill)
        info = json.loads(bridge.stdout.readline())
        url = 'https://jobs.example/p/1'
        answer = {}
        with mock.patch.dict(os.environ, {chrome_bridge.DIRECTORY: info['directory']}):
            reader = threading.Thread(target=lambda: answer.update(chrome_bridge.read(url)))
            started = time.monotonic()
            reader.start()
            status, location = 200, ''
            while status != 302 and time.monotonic() - started < 20:
                status, location = self.get(info['url'])
            self.assertEqual((status, location), (302, url))
            state = chrome_bridge.post_evidence(urllib.request.urlparse(info['url']),
                                                {'relay_error': 'Chrome blocked part of the page result'})
            reader.join(timeout=10)
        self.assertEqual(state, 'saved')
        self.assertEqual(answer.get('error'), 'Chrome blocked part of the page result')
        self.assertLess(time.monotonic() - started, 20)
        (pathlib.Path(info['directory']) / 'stopped').write_text('The scan step was stopped.')
        self.assertIn('>DONE</p>', self.get(info['url'])[1])


class LedgerTests(Profile):
    def test_nothing_recorded_means_chrome_is_never_asked(self):
        with mock.patch.object(chrome_tabs, 'run_script') as script:
            self.assertEqual(chrome_tabs.sweep(), {})
            self.assertEqual(chrome_tabs.sweep(everything=True), {})
            chrome_tabs.add_session(os.getpid(), self.root, self.root / 'scratch')
            self.assertEqual(chrome_tabs.sweep(), {})
        script.assert_not_called()

    def test_only_the_tab_of_a_dead_session_is_closed(self):
        self.chrome({7001: 'https://jobs.example/p/1', 7002: 'https://jobs.example/p/2', 9: 'https://mail.example/'})
        self.entry(7001, self.dead_pid())
        self.entry(7002, os.getpid())
        report = chrome_tabs.sweep()
        self.assertEqual(self.closed, [7001])
        self.assertEqual(report['closed'], ['7001'])
        self.assertEqual(list(chrome_tabs.load()['tabs']), ['7002'])

    def test_a_tab_the_user_took_over_is_left_open(self):
        self.chrome({7001: 'https://bank.example/account'})
        self.entry(7001, self.dead_pid())
        chrome_tabs.sweep()
        self.assertEqual(self.closed, [])
        self.assertEqual(chrome_tabs.load()['tabs'], {})

    def test_a_tab_id_from_an_earlier_chrome_is_not_closed(self):
        self.chrome({7001: 'https://jobs.example/p/1'}, pid=9999)
        self.entry(7001, self.dead_pid(), chrome=4242)
        chrome_tabs.sweep()
        self.assertEqual(self.closed, [])
        self.assertEqual(chrome_tabs.load()['tabs'], {})

    def test_the_entry_is_kept_when_chrome_cannot_be_asked(self):
        self.chrome(None)
        self.entry(7001, self.dead_pid())
        report = chrome_tabs.sweep()
        self.assertEqual(self.closed, [])
        self.assertEqual(report['left'], ['7001'])
        self.assertIn('--check tabs', report['note'])
        self.assertIn('7001', chrome_tabs.load()['tabs'])

    def test_a_dead_session_loses_its_folder_and_its_ledger_line(self):
        scratch = self.root / 'scratch'
        scratch.mkdir()
        (scratch / 'pump.js').write_text('x')
        chrome_tabs.add_session(self.dead_pid(), scratch / 'bridge', scratch)
        chrome_tabs.sweep()
        self.assertFalse(scratch.exists())
        self.assertEqual(chrome_tabs.load()['sessions'], {})

    def test_the_scripts_never_start_chrome_and_close_by_id_only(self):
        for script in (chrome_tabs.LIST, chrome_tabs.CLOSE):
            self.assertIn('is not running then return ""', script)
        self.assertIn('whose id is n', chrome_tabs.CLOSE)
        with mock.patch.object(chrome_tabs, 'run_script', return_value='7001\n') as script:
            self.assertEqual(chrome_tabs.close_tabs([7001, 7002]), {7001})
            self.assertEqual(chrome_tabs.close_tabs([]), set())
        script.assert_called_once_with(chrome_tabs.CLOSE, 7001, 7002)

    def test_a_process_that_ended_but_was_not_collected_is_not_alive(self):
        process = subprocess.Popen([sys.executable, '-c', 'pass'])
        self.addCleanup(process.wait)
        deadline = time.monotonic() + 10
        while chrome_tabs.alive(process.pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertFalse(chrome_tabs.alive(process.pid))
        self.assertFalse(chrome_tabs.alive(None))
        self.assertTrue(chrome_tabs.alive(os.getpid()))

    def test_check_names_the_setting_to_change(self):
        with mock.patch.object(chrome_tabs, 'run_script', return_value=None):
            self.assertIn('Automation', chrome_tabs.check())
        with mock.patch.object(chrome_tabs, 'run_script', return_value='7001\thttps://jobs.example/\n'):
            self.assertEqual(chrome_tabs.check(), '')
            self.assertEqual(chrome_tabs.open_tabs(), {7001: 'https://jobs.example/'})


class DeadlineTests(Profile):
    """A stand-in session process: it records a tab, and it ends when asked or not at all."""

    def start(self, manner, direct=False):
        quiet = mock.patch.object(sys, 'stderr', io.StringIO())
        quiet.start()
        self.addCleanup(quiet.stop)
        self.chrome({7001: 'https://jobs.example/p/1'})
        bridge = self.root / 'bridge'
        bridge.mkdir()
        session = self.root / 'session.py'
        session.write_text(SESSION.format(scan=str(SCAN)))
        step = self.root / 'step.py'
        step.write_text(STEP)
        self.command = [sys.executable, str(step), str(session), str(bridge), str(self.root / 'scratch'), manner]
        if direct:
            return bridge, None
        process = subprocess.Popen(self.command, start_new_session=True)
        self.addCleanup(process.wait)
        self.addCleanup(lambda: run_limited.terminate_tree(process.pid, grace=0, session_grace=0))
        self.wait_for(bridge / 'ready')
        return bridge, process

    def wait_for(self, path):
        deadline = time.monotonic() + 15
        while not path.exists():
            self.assertLess(time.monotonic(), deadline, f'{path.name} never appeared')
            time.sleep(0.05)

    def session_pid(self):
        return int(next(iter(chrome_tabs.load()['sessions'])))

    def test_a_stopped_step_lets_the_session_close_its_own_tab(self):
        bridge, process = self.start('polite')
        pump = self.session_pid()
        run_limited.terminate_tree(process.pid, grace=1, session_grace=10)
        self.assertTrue((bridge / 'closed-own-tab').exists())
        self.assertEqual((bridge / 'stopped').read_text(), 'The scan step was stopped.')
        self.assertFalse(chrome_tabs.alive(pump))
        self.assertIsNotNone(process.wait(timeout=5))
        self.assertEqual(self.closed, [])
        self.assertEqual(chrome_tabs.load(), {'sessions': {}, 'tabs': {}})

    def test_a_session_that_does_not_stop_is_killed_and_its_tab_is_closed(self):
        _, process = self.start('stubborn')
        pump = self.session_pid()
        run_limited.terminate_tree(process.pid, grace=1, session_grace=1)
        self.assertFalse(chrome_tabs.alive(pump))
        self.assertIsNotNone(process.wait(timeout=5))
        self.assertEqual(self.closed, [7001])
        self.assertEqual(chrome_tabs.load(), {'sessions': {}, 'tabs': {}})
        self.assertFalse((self.root / 'scratch').exists())

    def test_a_step_deadline_stops_every_process_and_closes_the_tab(self):
        bridge, _ = self.start('stubborn', direct=True)
        for number in (signal.SIGINT, signal.SIGTERM):
            self.addCleanup(signal.signal, number, signal.getsignal(number))
        result = {}
        with mock.patch.object(chrome_tabs, 'SESSION_GRACE', 1):
            watcher = threading.Thread(target=lambda: (self.wait_for(bridge / 'ready'),
                                                       result.update(pump=self.session_pid())))
            watcher.start()
            status = run_limited.run(3, 'step', self.command)
            watcher.join()
        self.assertEqual(status, 124)
        self.assertFalse(chrome_tabs.alive(result['pump']))
        self.assertEqual(self.closed, [7001])
        self.assertEqual(chrome_tabs.load(), {'sessions': {}, 'tabs': {}})

    def test_stop_all_ends_every_session_and_closes_every_tab(self):
        _, process = self.start('stubborn')
        pump = self.session_pid()
        report = chrome_tabs.stop_all(grace=1)
        self.assertFalse(chrome_tabs.alive(pump))
        self.assertEqual(self.closed, [7001])
        self.assertEqual(report, {'sessions': 1, 'closed': ['7001'], 'left': []})
        self.assertEqual(chrome_tabs.stop_all(grace=1), {})


class IdentityTests(Profile):
    OTHER = 'Mon Jan  1 00:00:00 2001'

    def test_a_pid_that_another_process_now_has_is_not_the_session(self):
        mine = os.getpid()
        self.assertTrue(chrome_tabs.alive(mine))
        self.assertTrue(chrome_tabs.alive(mine, chrome_tabs.born(mine)))
        self.assertFalse(chrome_tabs.alive(mine, self.OTHER))
        self.assertTrue(chrome_tabs.live(mine, {}))

    def test_stop_all_never_stops_a_process_that_only_shares_the_pid(self):
        self.chrome({7001: 'https://jobs.example/p/1'})
        victim = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(600)'], start_new_session=True)
        self.addCleanup(lambda: (victim.kill(), victim.wait()))
        scratch = self.root / 'scratch'
        scratch.mkdir()
        chrome_tabs._edit(lambda data: data['sessions'].update(
            {str(victim.pid): dict(directory=str(scratch), scratch=str(scratch), born=self.OTHER)}))
        chrome_tabs._edit(lambda data: data['tabs'].update({'7001': dict(
            owner=victim.pid, born=self.OTHER, hosts=['jobs.example'], chrome=4242, seen=time.time())}))
        report = chrome_tabs.stop_all(grace=1)
        self.assertIsNone(victim.poll())
        self.assertEqual(report['sessions'], 0)
        self.assertEqual(self.closed, [7001])
        self.assertFalse(scratch.exists())
        self.assertEqual(chrome_tabs.load(), {'sessions': {}, 'tabs': {}})

    def test_new_entries_record_when_their_process_started(self):
        self.chrome({})
        chrome_tabs.add_session(os.getpid(), self.root, self.root)
        tabs = chrome_tabs.Tabs()
        tabs.note(7001, 'https://jobs.example/p/1')
        data = chrome_tabs.load()
        self.assertEqual(data['sessions'][str(os.getpid())]['born'], chrome_tabs.born(os.getpid()))
        self.assertEqual(data['tabs']['7001']['born'], chrome_tabs.born(os.getpid()))
        self.assertRegex(chrome_tabs.born(os.getpid()), r'^\w{3} \w{3} +\d+ \d\d:\d\d:\d\d \d{4}$')


class LedgerFailureTests(Profile):
    def sleeper(self):
        process = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(600)'], start_new_session=True)
        self.addCleanup(lambda: (process.kill(), process.wait()))
        return process

    def test_a_step_is_stopped_when_the_tab_cleanup_fails(self):
        process = self.sleeper()
        with mock.patch.object(chrome_tabs, 'ask_to_finish', side_effect=RuntimeError('ledger')), \
             mock.patch.object(chrome_tabs, 'sweep', side_effect=OSError('ledger')), \
             mock.patch.object(sys, 'stderr', io.StringIO()) as said:
            self.assertEqual(run_limited.terminate_tree(process.pid, grace=1), {})
        self.assertEqual(process.wait(timeout=5), -signal.SIGTERM)
        self.assertIn('tab cleanup failed before the stop', said.getvalue())
        self.assertIn('tab cleanup failed after the stop', said.getvalue())

    def test_a_ledger_that_cannot_be_locked_reads_as_empty_and_raises_nothing(self):
        chrome_tabs.add_session(os.getpid(), self.root, self.root)
        folder = chrome_tabs.ledger().parent
        chrome_tabs.ledger().with_suffix('.lock').unlink()
        folder.chmod(0o500)
        self.addCleanup(folder.chmod, 0o700)
        with mock.patch.object(sys, 'stderr', io.StringIO()) as said:
            self.assertEqual(chrome_tabs.load(), {'sessions': {}, 'tabs': {}})
            chrome_tabs.Tabs().note(7001, 'https://jobs.example/p/1')
            self.assertEqual(chrome_tabs.sweep(), {})
            process = self.sleeper()
            run_limited.terminate_tree(process.pid, grace=1)
        self.assertEqual(process.wait(timeout=5), -signal.SIGTERM)
        self.assertIn('tab ledger not usable', said.getvalue())


class StalledSessionTests(Profile):
    def folder(self):
        directory = self.root / 'queue'
        directory.mkdir()
        return directory

    def test_only_a_session_that_a_new_one_can_replace_counts_as_stalled(self):
        directory = self.folder()
        self.assertFalse(chrome_bridge.stalled(directory))
        (directory / 'a.dispatched').touch()
        self.assertFalse(chrome_bridge.stalled(directory))
        old = time.time() - chrome_bridge.STALL - 5
        os.utime(directory / 'a.dispatched', (old, old))
        self.assertTrue(chrome_bridge.stalled(directory))
        (directory / 'a.response').write_text('{}')
        self.assertFalse(chrome_bridge.stalled(directory))
        for reason, expected in ((chrome_bridge.NO_PAGE, True), (chrome_bridge.NO_REPLY + '\n', True),
                                 ('Claude hit a usage limit: resets 11am', False), ('WRONG-PROFILE', False),
                                 ('The scan step was stopped.', False)):
            (directory / 'stopped').write_text(reason)
            self.assertEqual(chrome_bridge.stalled(directory), expected, reason)

    def test_a_stalled_session_is_replaced_a_limited_number_of_times(self):
        first = self.folder()
        (first / 'stopped').write_text(chrome_bridge.NO_PAGE)
        halted, launched = [], []

        def halt(session, grace=None):
            halted.append((session['directory'], grace))
            os.environ.pop(chrome_bridge.DIRECTORY, None)

        def launch(_discovery):
            directory = self.root / f'queue-{len(launched)}'
            directory.mkdir()
            (directory / 'stopped').write_text(chrome_bridge.NO_PAGE)
            launched.append(directory)
            os.environ[chrome_bridge.DIRECTORY] = str(directory)
            os.environ[chrome_bridge.MODE] = 'pages'
            return {'directory': directory}

        env = mock.patch.dict(os.environ, {chrome_bridge.DIRECTORY: str(first), chrome_bridge.MODE: 'pages'})
        env.start()
        self.addCleanup(env.stop)
        for name, value in (('_OWNED', {'directory': first}), ('_RESTARTED', 0), ('_halt', halt), ('_launch', launch)):
            patch = mock.patch.object(chrome_bridge, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        os.environ.pop('JOBKIT_PAGE_FIXTURE', None)
        with mock.patch.object(sys, 'stderr', io.StringIO()):
            seen = [chrome_bridge.keep_pages() for _ in range(chrome_bridge.RESTARTS + 2)]
        self.assertEqual(halted[0], (first, chrome_bridge.RESTART_GRACE))
        self.assertEqual(len(launched), chrome_bridge.RESTARTS)
        self.assertEqual(seen[0], str(launched[0]))
        self.assertEqual(seen[-1], str(launched[-1]))

    def test_a_google_or_linkedin_session_is_replaced_after_a_page_with_no_result(self):
        first = self.folder()
        (first / 'stopped').write_text(chrome_bridge.NO_REPLY)
        halted, launched = [], []

        def launch(discovery):
            directory = self.root / f'found-{len(launched)}'
            directory.mkdir()
            launched.append((directory, discovery))
            os.environ[chrome_bridge.DIRECTORY] = str(directory)
            os.environ[chrome_bridge.MODE] = 'discovery'
            return {'directory': directory}

        env = mock.patch.dict(os.environ, {chrome_bridge.DIRECTORY: str(first), chrome_bridge.MODE: 'discovery'})
        env.start()
        self.addCleanup(env.stop)
        for name, value in (('_FOUND', {'directory': first}), ('_RESTARTED', 0), ('_launch', launch),
                            ('_halt', lambda session, grace=None: halted.append((session['directory'], grace)))):
            patch = mock.patch.object(chrome_bridge, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        os.environ.pop('JOBKIT_PAGE_FIXTURE', None)
        with mock.patch.object(sys, 'stderr', io.StringIO()):
            chrome_bridge.keep_discovery()
            chrome_bridge.keep_discovery()
        self.assertEqual(halted, [(first, chrome_bridge.RESTART_GRACE)])
        self.assertEqual(launched, [(self.root / 'found-0', True)])
        self.assertEqual(os.environ[chrome_bridge.DIRECTORY], str(launched[0][0]))
        # A reason that ends the run starts no new session.
        (launched[0][0] / 'stopped').write_text(chrome_bridge.NO_LOGIN)
        chrome_bridge.keep_discovery()
        self.assertEqual(len(launched), 1)
        with self.assertRaises(chrome_bridge.Unavailable) as failure:
            chrome_bridge.read('https://www.google.com/search?q=qa')
        self.assertEqual(str(failure.exception), chrome_bridge.NO_LOGIN)

    def test_a_healthy_session_is_kept(self):
        directory = self.folder()
        env = mock.patch.dict(os.environ, {chrome_bridge.DIRECTORY: str(directory), chrome_bridge.MODE: 'pages'})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('JOBKIT_PAGE_FIXTURE', None)
        with mock.patch.object(chrome_bridge, '_OWNED', {'directory': directory}), \
             mock.patch.object(chrome_bridge, '_halt', side_effect=AssertionError('must not stop')):
            self.assertEqual(chrome_bridge.keep_pages(), str(directory))

    def test_a_page_that_waits_its_turn_does_not_stop_a_working_session(self):
        for working in (True, False):
            with self.subTest(working=working):
                directory = self.root / f'queue-{working}'
                directory.mkdir()
                url = 'https://jobs.example/p/1'
                key = hashlib.sha256(url.encode()).hexdigest()
                (directory / 'heartbeat').touch()
                other = directory / 'other.response'
                other.touch()
                if not working:
                    old = time.time() - chrome_bridge.TIMEOUT - 5
                    os.utime(other, (old, old))
                clock = iter([0] + [chrome_bridge.TIMEOUT + 1] * 5)

                def answer(_seconds):
                    (directory / f'{key}.response').write_text('{"body": "page"}')

                with mock.patch.dict(os.environ, {chrome_bridge.DIRECTORY: str(directory),
                                                  chrome_bridge.MODE: 'pages'}), \
                     mock.patch.object(chrome_bridge.time, 'monotonic', lambda: next(clock)), \
                     mock.patch.object(chrome_bridge.time, 'sleep', answer):
                    os.environ.pop('JOBKIT_PAGE_FIXTURE', None)
                    if working:
                        self.assertEqual(chrome_bridge.read(url), {'body': 'page'})
                        self.assertFalse((directory / 'stopped').exists())
                    else:
                        with self.assertRaises(chrome_bridge.Unavailable):
                            chrome_bridge.read(url)
                        self.assertEqual((directory / 'stopped').read_text(), chrome_bridge.NO_REPLY)

    def test_a_reader_of_a_replaced_session_fails_at_once(self):
        gone = self.root / 'gone'
        with mock.patch.dict(os.environ, {chrome_bridge.DIRECTORY: str(gone)}):
            os.environ.pop('JOBKIT_PAGE_FIXTURE', None)
            with self.assertRaises(chrome_bridge.Unavailable) as raised:
                chrome_bridge.read('https://jobs.example/p/1')
        self.assertEqual(str(raised.exception), chrome_bridge.GONE)


class ExitTests(Profile):
    def test_a_scan_that_ends_without_a_stop_call_still_tells_its_session_to_finish(self):
        script = self.root / 'owner.py'
        script.write_text(OWNER.format(scan=str(SCAN)))
        marker = self.root / 'pump-was-told'
        env = {key: value for key, value in os.environ.items()
               if key not in (chrome_bridge.DIRECTORY, chrome_bridge.MODE, 'JOBKIT_PAGE_FIXTURE')}
        done = subprocess.run([sys.executable, str(script), str(marker)], env=env,
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        scratch = done.stdout.strip()
        self.assertIn('jobkit-chrome-session-', scratch)
        self.assertTrue(marker.exists(), 'the session never saw the finished file')
        self.assertFalse(os.path.exists(scratch))
        self.assertEqual(chrome_tabs.load(), {'sessions': {}, 'tabs': {}})


class WorkerTests(unittest.TestCase):
    def test_a_page_timeout_stops_the_worker_and_not_what_the_parent_holds(self):
        directory = tempfile.mkdtemp(prefix='jobkit-worker-')
        self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        script = pathlib.Path(directory) / 'slow.py'
        script.write_text('import time\ntime.sleep(600)\n')
        held = []

        def prepare():
            if not held:
                held.append(subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(600)'],
                                             start_new_session=True))

        self.addCleanup(lambda: [(process.kill(), process.wait()) for process in held])
        with mock.patch.dict(os.environ, {'JOBKIT_ME': directory}):
            with run_limited.LinkWorker(script, seconds=1, prepare=prepare) as worker:
                with self.assertRaises(TimeoutError):
                    worker.request({'url': 'https://jobs.example/p/1'})
                self.assertIsNone(worker.process)
                self.assertIsNone(held[0].poll())
                with self.assertRaises(TimeoutError):
                    worker.request({'url': 'https://jobs.example/p/2'})
        self.assertEqual(len(held), 1)
        self.assertIsNone(held[0].poll())

    def test_a_worker_is_replaced_when_what_it_depends_on_changes(self):
        directory = tempfile.mkdtemp(prefix='jobkit-worker-')
        self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        script = pathlib.Path(directory) / 'echo.py'
        script.write_text('import json, os, sys\nfor line in sys.stdin:\n'
                          '    print(json.dumps({"result": os.getpid()}), flush=True)\n')
        basis = iter(['queue-1', 'queue-1', 'queue-2'])
        with mock.patch.dict(os.environ, {'JOBKIT_ME': directory}):
            with run_limited.LinkWorker(script, seconds=20, prepare=lambda: next(basis)) as worker:
                first, same, new = (worker.request({}) for _ in range(3))
        self.assertEqual(first, same)
        self.assertNotEqual(same, new)

    def test_the_scans_keep_the_session_in_the_parent(self):
        self.assertIn('prepare=page_read.keep', (SCAN / 'google_scan.py').read_text())
        self.assertIn('prepare=chrome_bridge.keep_pages', (SCAN / 'scan_agent.py').read_text())
        self.assertIn('prepare=chrome_bridge.keep_pages', (SCAN / 'verify.py').read_text())
        with mock.patch.object(chrome_bridge, 'ensure_pages', side_effect=chrome_bridge.Unavailable('down')):
            chrome_bridge.keep_pages()


class ScriptTests(unittest.TestCase):
    def opened(self, answers):
        """What open_report opens when the server answers on try number `answers`. 0: it never answers."""
        text = (SCAN / 'daily-agent.sh').read_text()
        body = 'open_report() {' + text.partition('open_report() {')[2].partition('\n}')[0] + '\n}\n'
        for command in ('/usr/bin/curl', '/usr/bin/open'):
            self.assertIn(command, body)
            body = body.replace(command, 'fake_' + command.rpartition('/')[2])
        body = body.replace('>/dev/null || true', '|| true')
        script = f"""PORT=8777 REPORT=/me/scan/report.html tries=0
limit() {{ shift 2; "$@"; }}
sleep() {{ SECONDS=$((SECONDS + $1)); }}
fake_curl() {{ tries=$((tries + 1)); (( {answers} && tries >= {answers} )); }}
fake_open() {{ echo "$1"; }}
{body}open_report"""
        env = {name: value for name, value in os.environ.items() if name != 'JOBKIT_DRY_RUN_FIXTURE'}
        return subprocess.run(['/bin/bash', '-uc', script], env=env, capture_output=True, text=True,
                              timeout=20).stdout.strip()

    def test_the_report_opens_from_the_server_also_when_it_answers_late(self):
        self.assertEqual(self.opened(1), 'http://127.0.0.1:8777/')
        self.assertEqual(self.opened(4), 'http://127.0.0.1:8777/')

    def test_the_report_opens_as_a_file_only_when_the_server_never_answers(self):
        self.assertEqual(self.opened(0), '/me/scan/report.html')

    def test_the_daily_run_sweeps_tabs_at_both_ends(self):
        text = (SCAN / 'daily-agent.sh').read_text()
        self.assertIn('step 60 chrome_tabs.py --sweep', text)
        finish = text.partition('finish() {')[2].partition('\n}')[0]
        self.assertIn('chrome_tabs.py" --stop-all', finish)
        self.assertLess(finish.index('--stop-all'), finish.index('pkill'))

    def result(self, **event):
        directory = pathlib.Path(tempfile.mkdtemp(prefix='jobkit-result-'))
        self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        trace = directory / 'trace.jsonl'
        trace.write_text('not json\n' + json.dumps(dict(type='result', **event)) + '\n')
        with mock.patch.object(sys, 'stdout', io.StringIO()) as said:
            chrome_bridge.session_result(str(trace), str(directory))
        stopped = directory / 'stopped'
        return said.getvalue(), stopped.read_text() if stopped.exists() else None

    def test_only_a_failed_session_counts_as_a_claude_limit(self):
        limit = "You've hit your weekly limit \u00b7 resets 11am (UTC)"
        said, stopped = self.result(result=limit, is_error=True, api_error_status=429)
        self.assertEqual(said.strip(), limit)
        self.assertTrue(stopped.startswith('Claude hit a usage limit: You'))
        report = 'Processed 40 pages.\nOne page returned a rate limit error (HTTP 429). usage limit text on a page.'
        self.assertEqual(self.result(result=report, is_error=False), (report + '\n', None))
        self.assertEqual(self.result(result='WRONG-PROFILE', is_error=False)[1], 'WRONG-PROFILE\n')

    def test_a_failed_login_stops_the_pump_and_says_how_to_log_in(self):
        expired = ('Failed to authenticate: this login reached its time limit and cannot be renewed. '
                   'Run `claude auth login` to sign in again')
        said, stopped = self.result(result=expired, is_error=True, api_error_status=None, terminal_reason='api_error')
        self.assertEqual(said.strip(), expired)
        self.assertTrue(stopped.startswith(chrome_bridge.NO_LOGIN))
        self.assertIn('claude auth login', chrome_bridge.NO_LOGIN)
        self.assertTrue(chrome_bridge.lost(stopped))
        page = 'Read 3 pages. One page said: Failed to authenticate.'
        self.assertEqual(self.result(result=page, is_error=False)[1], None)

    def test_the_stop_reasons_that_end_a_run_are_known(self):
        text = (SCAN / 'chrome_pump.sh').read_text()
        self.assertIn(f'echo "{chrome_bridge.QUICK_END}; see $LOG" >"$DIR/stopped"', text)
        for reason in (chrome_bridge.QUICK_END + '; see chrome-pump.log\n', 'WRONG-PROFILE\n', 'BROWSER-MISSING',
                       chrome_bridge.LIMIT + ': resets 11am', chrome_bridge.NO_LOGIN):
            self.assertTrue(chrome_bridge.lost(reason), reason)
        for reason in (chrome_bridge.NO_REPLY, chrome_bridge.NO_PAGE, '', None):
            self.assertFalse(chrome_bridge.lost(reason), reason)

    def test_a_stop_reason_is_read_without_its_line_break(self):
        directory = pathlib.Path(tempfile.mkdtemp(prefix='jobkit-stopped-'))
        self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        (directory / 'stopped').write_text(chrome_bridge.QUICK_END + '; see chrome-pump.log\n')
        with mock.patch.dict(os.environ, {chrome_bridge.DIRECTORY: str(directory), chrome_bridge.MODE: 'pages'}), \
                self.assertRaises(chrome_bridge.Unavailable) as failure:
            os.environ.pop('JOBKIT_PAGE_FIXTURE', None)
            chrome_bridge.read('https://jobs.example/p/1')
        self.assertEqual(str(failure.exception), chrome_bridge.QUICK_END + '; see chrome-pump.log')

    def test_the_pump_logs_the_exit_status_of_the_claude_session(self):
        text = (SCAN / 'chrome_pump.sh').read_text()
        session = text.partition('session() {')[2].partition('\n}')[0]
        self.assertIn('local status=${PIPESTATUS[0]}', session)
        self.assertLess(session.index('PIPESTATUS'), session.index('--result'))
        self.assertTrue(session.rstrip().endswith('return "$status"'))
        self.assertIn('session "$@"\n    status=$?\n', text)
        self.assertIn('session end, exit $status"', text)

    def test_the_pump_starts_chrome_and_reads_the_result_of_its_own_session(self):
        text = (SCAN / 'chrome_pump.sh').read_text()
        loop = text.partition('while [[ -d $DIR')[2]
        self.assertLess(loop.index('/usr/bin/open -g -a "Google Chrome"'), loop.index('session "$@"'))
        self.assertIn('/usr/bin/pgrep -x "Google Chrome" >/dev/null ||', loop)
        self.assertIn('chrome_bridge.py" --result "$trace" "$DIR" >>"$LOG"', text)
        self.assertNotIn('rate limit', text)

    def test_the_session_log_is_kept_with_the_scan_logs(self):
        with mock.patch.dict(os.environ, {'JOBKIT_ME': '/tmp/jobkit-example/me'}):
            self.assertEqual(str(chrome_tabs.ledger().with_name('chrome-pump.log')),
                             '/tmp/jobkit-example/me/scan/chrome-pump.log')
        self.assertIn("with_name('chrome-pump.log')", (SCAN / 'chrome_bridge.py').read_text())


if __name__ == '__main__':
    unittest.main()
