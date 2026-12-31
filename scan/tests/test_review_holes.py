"""Jobs stay visible and get reviewed when a step dies, times out or cannot read a page."""
import atexit
import os
import pathlib
import sys
import tempfile

_root = tempfile.TemporaryDirectory(prefix="jobkit-tests-")
atexit.register(_root.cleanup)
_me = pathlib.Path(_root.name) / "me"
_me.mkdir()
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import scan_fixture
_values = {**scan_fixture.EXTRA, **scan_fixture.SEARCH,
           "ROLE_NOUN": "software QA", "TARGET_LABEL": "senior", "HOME_LABEL": "Brazil"}
(_me / "search.py").write_text("".join(f"{k} = {v!r}\n" for k, v in _values.items()), encoding="utf-8")
scan_fixture.bind(_me)
os.environ.setdefault("JOB_SCAN_AGENT", "claude")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import contextlib
import io
import itertools
import json
from pathlib import Path
import unittest
from unittest import mock

import browser_reader
import chrome_bridge
import scan_agent as agent
import scan_agent_state as state
import bodies
import marks
import report
import review_decisions
import rule_reports
import runlog
import scan_review as agent_review
import verify


def patch(case, obj, name, value):
    patcher = mock.patch.object(obj, name, value)
    patched = patcher.start()
    case.addCleanup(patcher.stop)
    return patched


@unittest.skipUnless(agent.LAUNCHER.exists(), 'job-classify skill is not installed')
class ReviewQueueTests(unittest.TestCase):
    def setUp(self):
        scan_fixture.bind(_me)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.board, self.google = self.root / 'board.json', self.root / 'google.json'
        self.board.write_text('{}')
        self.google.write_text('[]')
        for obj, name, path in (
            (report, 'BOARD', self.board), (report, 'GOOGLE', self.google),
            (bodies, 'F', self.root / 'bodies.gz'), (marks, 'F', self.root / 'marks.json'),
            (review_decisions, 'F', self.root / 'reviews.json'),
            (rule_reports, 'F', self.root / 'reports.json'),
            (state, 'F', self.root / 'pending.json'), (runlog, 'F', self.root / 'runs.json'),
            (runlog, 'LOCK', self.root / '.runs.lock'),
            (getattr(report, 'linkedin_scan', None), 'CACHE', self.root / 'linkedin.json'),
        ):
            if obj is None or not hasattr(obj, name):
                continue
            patch(self, obj, name, path)
        patch(self, report, 'main', mock.Mock())
        self.shared = agent.shared_classifier()
        self.before = self.root / 'run' / 'before.json'
        agent.snapshot(self.before)
        self.url = self.job_url(1)

    def job_url(self, number):
        return f'https://jobs.lever.co/example/00000000-0000-0000-0000-{number:012d}'

    def add(self, url=None, *, loc='Remote LATAM', closed='', body=None):
        url = url or self.url
        job = dict(url=url, title='Senior QA Engineer', loc=loc, country='', remote=True,
                   body=body or f'Build automated software tests. {loc} hiring.')
        board = json.loads(self.board.read_text())
        board[url] = dict(company='example', title=job['title'], loc=loc, blocked=[],
                          check=[], date='2026-10-08', closed=closed)
        self.board.write_text(json.dumps(board))
        values = bodies.load()
        bodies.put(values, url, job)
        bodies.save(values)
        return job

    def output(self, source, bucket='clean'):
        decision = dict(bucket=bucket, access_status=source['access_status'],
                        location_eligible='no' if bucket == 'country' else 'yes',
                        software_qa='yes', arrangement='remote', legal_restriction=False,
                        reason='Software QA with explicitly advertised hiring scope.',
                        evidence_ids=list(self.shared.evidence_registry(source['job']))[:3])
        self.shared.validate(decision, source)
        return {**decision, 'category': agent_review.LABELS[bucket],
                'evidence': self.shared.resolve_evidence(decision, source), 'model': agent.MODEL,
                'effort': 'high', 'seconds': 1.0, 'usage': {}}

    def run_check(self, classifier=None, **options):
        with mock.patch.object(agent, 'classify', side_effect=classifier or (lambda source, *_: self.output(source))) as call, \
                contextlib.redirect_stdout(io.StringIO()):
            result = agent.run(self.before, **options)
        return result, call

    def test_a_job_found_by_a_run_that_died_before_the_review_is_queued(self):
        self.add()
        agent.snapshot(self.before)
        result, call = self.run_check()
        self.assertEqual((call.call_count, result['reviewed'], result['pending']), (1, 1, 0))

    def test_a_conflicting_review_is_saved_as_check_and_not_repeated(self):
        self.add()
        result, call = self.run_check(lambda source, *_: self.output(source, 'country'))
        self.assertEqual((call.call_count, result['reviewed'], result['pending']), (1, 1, 0))
        saved = review_decisions.load()[self.url]
        self.assertEqual((saved['bucket'], saved['location_eligible']), ('check', 'unclear'))
        self.assertIn('Hiring scope may include an eligible location', saved['reason'])
        agent.snapshot(self.before)
        result, call = self.run_check()
        call.assert_not_called()
        self.assertEqual(result['pending'], 0)

    def test_every_fourth_pick_goes_to_the_row_that_waited_longest(self):
        for number in range(1, 6):
            self.add(self.job_url(number))
        old = self.job_url(9)
        self.add(old)
        state.save({old: dict(url=old, status='failed', browser_attempts=3,
                              last_browser_attempt='2000-01-01T10:00:00+00:00')})
        seen = []
        def classify(source, *_):
            seen.append(source['job']['url'])
            return self.output(source)
        self.run_check(classify, limit=4)
        self.assertEqual(len(seen), 4)
        self.assertEqual(seen[3], old)
        self.assertTrue(all(item.get('queued') for item in state.load().values()))

    def since(self, replies, *options):
        """Run --since with a worker that answers one reply per job."""
        answers = iter(replies)
        asked = []

        class Worker(contextlib.nullcontext):
            def __init__(self, *_arguments, **_options):
                super().__init__(self)

            def request(self, value):
                asked.append(value)
                reply = next(answers)
                if reply == 'ok':
                    source = dict(access_status='live', job=dict(url=value['row']['url']))
                    reply = {'source': source, 'value': None}
                return {**reply, 'model': agent.MODEL, 'effort': 'high'}

        with mock.patch.object(agent, 'LinkWorker', Worker), \
                mock.patch.object(agent, 'LOCK', self.root / '.agent-check.lock'), \
                contextlib.redirect_stdout(io.StringIO()):
            code = agent.main(['--since', str(self.before), *options])
        return code, asked, runlog.last('agent_check', ok_only=False)

    def test_a_backlog_is_counted_but_does_not_fail_the_step(self):
        self.add()
        self.add(self.job_url(2))
        unread = {'error': 'Chrome did not expose a complete posting', 'access_status': 'unread'}
        code, _, record = self.since([unread, 'ok'])
        self.assertEqual((code, record['ok'], record['pending']), (0, True, 1))
        self.assertEqual(record['why'], '1 job(s) awaiting agent review')

    def test_a_paused_review_fails_the_step(self):
        self.add()
        code, _, record = self.since([{'pause': 'usage limit'}])
        self.assertEqual((code, record['ok']), (1, False))

    def test_no_new_review_starts_after_the_time_budget(self):
        self.add()
        self.add(self.job_url(2))
        with mock.patch.object(agent.time, 'monotonic', side_effect=itertools.count(0, 10)):
            code, asked, record = self.since(['ok', 'ok'], '--budget', '15')
        self.assertEqual((code, len(asked), record['pending']), (0, 1, 1))

    def test_a_job_with_two_spellings_of_its_link_is_reviewed_once(self):
        self.add()
        self.add(self.url + '?utm_source=feed')
        result, call = self.run_check()
        self.assertEqual((call.call_count, result['reviewed'], result['pending']), (1, 1, 0))

    def test_a_pending_job_folded_into_another_spelling_is_not_stuck(self):
        self.add()
        other = self.url + '?utm_source=feed'
        self.add(other)
        state.save({other: dict(url=other, status='failed')})
        result, call = self.run_check()
        self.assertEqual((call.call_count, result['pending']), (1, 0))
        self.assertEqual(state.load(), {})

    def test_reports_are_rewritten_under_their_lock(self):
        self.add()
        rule_reports.add(self.url, 'country')
        held, writes = [], []
        real = agent_review.storage.write_json

        @contextlib.contextmanager
        def locked():
            held.append(True)
            try:
                yield
            finally:
                held.pop()

        def write(path, value, **options):
            if path == rule_reports.F:
                writes.append(bool(held))
            real(path, value, **options)

        with mock.patch.object(rule_reports, 'locked', locked), \
                mock.patch.object(agent_review.storage, 'write_json', side_effect=write):
            self.run_check()
        self.assertEqual(writes, [True])
        self.assertFalse(rule_reports.load()[0]['open'])

    def test_closed_and_dismissed_rows_without_a_review_are_not_queued(self):
        self.add(closed='2026-10-09')
        self.add(self.job_url(2))
        marks.set_fields(self.job_url(2), state='luna_filtered')
        agent.snapshot(self.before)
        result, call = self.run_check()
        call.assert_not_called()
        self.assertEqual(result['pending'], 0)


class VerificationResultTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        patch(self, verify, 'RESULTS', root / 'link-checks.json')
        patch(self, runlog, 'F', root / 'runs.json')
        patch(self, runlog, 'LOCK', root / '.runs.lock')
        patch(self, sys, 'argv', ['verify.py', '--all'])

    def rows(self, count):
        return [dict(url=f'https://jobs.example/{n}', company='example', title='Role', bucket='clean')
                for n in range(count)]

    def verify(self, results):
        """Run main() where each row gets (status, link, evidence, reason, timed out)."""
        rows = self.rows(len(results))
        with mock.patch.object(verify.report, 'load', return_value=rows), \
                mock.patch.object(verify, 'check_rows', side_effect=lambda ordered, _stop: iter(
                    [(row, results[rows.index(row)]) for row in ordered])), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.code = verify.main()
        return json.loads(verify.RESULTS.read_text())

    TIMEOUT = ('unknown', '', None, 'link check timed out after 120 seconds', True)

    def test_a_run_that_lost_chrome_is_reported_and_leaves_its_rows_for_the_next_run(self):
        gone = ('unknown', '', None, 'link not checked: ' + verify.chrome_bridge.NO_CALLS, False)
        live = ('live', 'https://jobs.example/0', None, '', False)
        earlier = dict(status='live', link='https://jobs.example/25', date='2026-10-02')
        verify.RESULTS.write_text(json.dumps({'https://jobs.example/25': earlier}))
        saved = self.verify([live] * 20 + [gone] * verify.CHROME_GONE_ROWS)
        self.assertEqual(len(saved), 21)
        self.assertEqual(saved['https://jobs.example/25'], earlier)
        self.assertNotIn('https://jobs.example/26', saved)
        record = [entry for entry in json.loads(runlog.F.read_text()) if entry['kind'] == 'verification'][-1]
        self.assertFalse(record['ok'])
        self.assertEqual(self.code, 1)
        self.assertIn('Chrome stopped reading pages', record['why'])
        # Rows that asked Chrome for nothing do not end the streak.
        self.verify([gone, (*live, False)] * verify.CHROME_GONE_ROWS)
        self.assertEqual(self.code, 1)
        saved = self.verify([live] * 20 + [gone] * 3)
        record = [entry for entry in json.loads(runlog.F.read_text()) if entry['kind'] == 'verification'][-1]
        self.assertTrue(record['ok'])
        self.assertEqual(self.code, 0)

    def test_a_run_where_most_rows_were_not_checked_fails_the_step(self):
        live = ('live', 'https://jobs.example/0', None, '', False)
        self.verify([live] + [self.TIMEOUT] * 3)
        record = json.loads(runlog.F.read_text())[-1]
        self.assertEqual((self.code, record['ok']), (1, False))
        self.assertIn('3 of 4 rows could not be checked', record['why'])
        self.verify([live] * 3 + [self.TIMEOUT] * 3)
        self.assertEqual((self.code, json.loads(runlog.F.read_text())[-1]['ok']), (0, True))
        # A run of 1 or 2 rows does not fail the step.
        self.verify([self.TIMEOUT] * 2)
        self.assertEqual((self.code, json.loads(runlog.F.read_text())[-1]['ok']), (0, True))

    def test_a_run_whose_claude_login_ended_stops_and_leaves_its_rows_for_the_next_run(self):
        live = ('live', 'https://jobs.example/0', None, '', False)
        for text in (chrome_bridge.QUICK_END + '; see /tmp/chrome-pump.log', chrome_bridge.NO_LOGIN, 'WRONG-PROFILE'):
            with self.subTest(text=text):
                gone = ('unknown', '', None, 'link not checked: ' + text, False)
                self.assertTrue(verify.chrome_gone(gone[3]))
                verify.RESULTS.write_text('{}')
                saved = self.verify([live] * 3 + [gone] * verify.CHROME_GONE_ROWS)
                self.assertEqual(len(saved), 3)
                record = [entry for entry in json.loads(runlog.F.read_text()) if entry['kind'] == 'verification'][-1]
                self.assertEqual((record['ok'], record['unknown']), (False, verify.CHROME_GONE_ROWS))
                self.assertIn('Chrome stopped reading pages', record['why'])

    def test_a_page_that_chrome_did_not_read_keeps_the_reason(self):
        row = dict(url='https://careers.example/open/qa-lead', company='example', title='QA Lead')
        self.assertIsNone(verify.board_of(row))
        unread = chrome_bridge.QUICK_END + '; see chrome-pump.log'
        with mock.patch.object(verify.g, 'read_page', return_value=('unknown', '')), \
                mock.patch.object(verify.g, 'page_state', return_value=(0, row['url'], '', unread)), \
                self.assertRaises(verify.Unread) as failure:
            verify.check(row)
        self.assertEqual(str(failure.exception), 'link not checked: ' + unread)
        self.assertTrue(verify.chrome_gone(str(failure.exception)))
        with mock.patch.object(verify.g, 'read_page', return_value=('unknown', 'Careers')), \
                mock.patch.object(verify.g, 'page_state', return_value=(200, row['url'], '<p>Careers</p>', '')), \
                mock.patch.object(verify, 'closure_evidence', return_value=None):
            self.assertEqual(verify.check(row), ('unknown', '', None))

    def test_an_unread_row_keeps_its_earlier_result(self):
        closed = dict(status='closed', link='', date='2026-10-01', closure_evidence={'posting_removed': True})
        moved = dict(status='live', link='https://jobs.example/moved', date='2026-10-02')
        verify.RESULTS.write_text(json.dumps({'https://jobs.example/0': closed, 'https://jobs.example/1': moved}))
        saved = self.verify([self.TIMEOUT, ('unknown', '', None, '', False), self.TIMEOUT])
        today = str(verify.datetime.date.today())
        first, second, new = (saved[row['url']] for row in self.rows(3))
        self.assertEqual(first, dict(closed, tried=today, reason=self.TIMEOUT[3]))
        self.assertEqual(second, dict(moved, tried=today))
        self.assertEqual((new['status'], new['date']), ('unknown', today))
        a, b = self.rows(2)
        order = {a['url']: dict(date='2026-10-01', tried='2026-10-09'), b['url']: dict(date='2026-10-05')}
        self.assertEqual(verify.oldest_first([a, b], order), [b, a])

    def test_a_run_that_could_not_check_most_rows_is_not_ok(self):
        live = ('live', 'https://jobs.example/0', None, '', False)
        for results, ok in (([self.TIMEOUT, self.TIMEOUT, self.TIMEOUT, live], False), ([self.TIMEOUT, live], True),
                            ([], True)):
            with self.subTest(rows=len(results)):
                self.verify(results)
                record = runlog.last('verification', ok_only=False)
                self.assertEqual(record['ok'], ok)
                if not ok:
                    self.assertEqual(record['why'], '3 of 4 rows could not be checked (3 timed out)')


class RemovalProofTests(unittest.TestCase):
    URL = 'https://jobs.ashbyhq.com/example/00000000-0000-0000-0000-000000000001'

    def check(self, final, markup):
        with mock.patch.dict(verify.g.FETCH, {'ashby': lambda *_: None}), \
                mock.patch.object(verify.g, 'page_state', return_value=(200, final, markup, '')), \
                mock.patch.object(verify.g, 'desktop_removed', return_value=False):
            return verify.check(dict(url=self.URL, company='example', title='Role'))

    def test_an_ashby_page_with_no_posting_is_closed_and_a_redirect_is_not(self):
        gone = '<title>Jobs</title>\nwindow.__appData = {"posting": null}'
        status, link, evidence = self.check(self.URL, gone)
        self.assertEqual((status, link, evidence['quote']), ('closed', '', '"posting": null'))
        board = 'https://jobs.ashbyhq.com/example'
        self.assertEqual(self.check(board, gone), ('unknown', '', None))


class GreenhouseNoPageTests(unittest.TestCase):
    """A Greenhouse link that gives Chrome no page is closed only when the company board says so."""
    JOB = 'https://boards.greenhouse.io/example/jobs/8055870'

    def read(self, closure, url=None, company='example'):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        url = url or self.JOB
        reader = browser_reader.Reader(root / 'reader')
        page = dict(id=0, url=url, page_title='', body='', verified_navigation=False,
                    read_at='2026-12-29T22:31:36-0300', error='Chrome returned no result for this page')
        reader.cache[url] = dict(page=page, metadata=dict(id=0, readable=False, title='', loc=''), audit=str(root))
        (root / 'audit').mkdir()
        with mock.patch.object(verify, 'closure_evidence', return_value=closure) as asked:
            try:
                return reader.source(dict(url=url, company=company, title='QA Engineer'), root / 'audit'), asked
            except browser_reader.UnreadPage as error:
                return error, asked

    def test_a_job_that_the_board_no_longer_lists_is_closed(self):
        proof = dict(current_board_read=True, target_absent=True, posting_removed=True, posting_status=404)
        source, asked = self.read(dict(proof))
        self.assertEqual((source['access_status'], source['job']['title'], asked.call_count), ('closed', 'QA Engineer', 1))
        self.assertEqual(source['closure_evidence']['posting_status'], 404)
        self.assertIn('company board', source['reader'])

    def test_a_job_still_on_the_board_and_a_job_of_another_board_stay_unread(self):
        error, asked = self.read(None)
        self.assertIsInstance(error, browser_reader.UnreadPage)
        self.assertEqual((str(error), asked.call_count), ('Chrome returned no result for this page', 1))
        error, asked = self.read({'posting_removed': True}, url='https://jobs.lever.co/example/1')
        self.assertIsInstance(error, browser_reader.UnreadPage)
        self.assertEqual(asked.call_count, 0)


class RemovalPageTests(unittest.TestCase):
    """Pages that say the job is gone, as Chrome read them on 29-12-2026."""

    def read(self, url, resolved, body, title='Job', status=200):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        reader = browser_reader.Reader(root / 'reader')
        page = dict(id=0, url=url, resolved_url=resolved, http_status=status, page_title=title, body=body,
                    read_at='2026-12-29T23:28:00-0300', verified_navigation=True, connected=True)
        reader.cache[url] = dict(page=page, metadata=dict(id=0, readable=True, title=title, loc=''), audit=str(root))
        (root / 'audit').mkdir()
        return reader.source(dict(url=url, company='example', title='QA Engineer'), root / 'audit')

    def test_a_teamtailor_job_on_the_employers_own_domain_says_it_is_no_longer_active(self):
        job = 'https://example.teamtailor.com/jobs/8182269-senior-qa-engineer'
        own = 'https://careers.example.com/jobs/8182269-senior-qa-engineer'
        gone = ('Skip to main content\nCAREER MENU\nSenior Quality Engineer\nThis position is no longer active\n\n'
                'Either the position was filled, or the ad has expired.\n')
        source = self.read(job, own, gone)
        self.assertEqual((source['access_status'], source['closure_evidence']['quote'].strip()),
                         ('closed', 'This position is no longer active'))
        live = 'Senior Quality Engineer\n' + 'Test the product and report the defects you find. ' * 30
        self.assertEqual(self.read(job, own, live)['access_status'], 'live')
        with self.assertRaises(ValueError):
            self.read(job, 'https://careers.example.com/jobs', gone)
        quoted = live + '\nThis position is no longer active\n' + 'More text about the team. ' * 60
        self.assertEqual(self.read(job, own, quoted)['access_status'], 'live')

    def test_an_airbnb_job_page_that_answers_404_is_a_removed_job(self):
        job = 'https://careers.airbnb.com/positions/8220091'
        gone = ("Careers\nSearch\nOops!\nWe can't seem to find the page you're looking for.\nError code: 404\n\n"
                'Here are some helpful links instead:\nHome\nSearch\nHelp\n')
        source = self.read(job, job + '/', gone, title='Page not found - Careers at Airbnb', status=404)
        self.assertEqual(source['access_status'], 'closed')
        self.assertIn("can't seem to find the page", source['closure_evidence']['quote'])
        with self.assertRaises(ValueError):
            self.read(job, job + '/', gone, title='Page not found - Careers at Airbnb', status=500)
        with self.assertRaises(ValueError):
            self.read(job, 'https://careers.airbnb.com/positions/', gone, title='Page not found', status=404)

    def test_a_linkedin_job_that_takes_no_applications_or_is_removed_is_closed(self):
        job = 'https://www.linkedin.com/jobs/view/4471811024/'
        paused = ('QA Test Engineer\nSão Paulo, Brazil · Reposted 1 week ago\n\nHybrid\nFull-time\n\n'
                  'Not currently accepting applications\n\n' + 'About the job. Test the product. ' * 80)
        source = self.read(job, job, paused)
        self.assertEqual((source['access_status'], source['closure_evidence']['quote'].strip()),
                         ('closed', 'Not currently accepting applications'))
        removed = ('Home\nJobs\n\nUnable to load the page\n\n'
                   'Job id provided may not be valid or the job posting has been removed.\n\nGo to Jobs\n')
        source = self.read(job, job, removed, title='Jobs | LinkedIn')
        self.assertEqual(source['access_status'], 'closed')
        self.assertIn('the job posting has been removed', source['closure_evidence']['quote'])
        self.assertEqual(self.read(job, job, 'QA Test Engineer\n' + 'About the job. Test the product. ' * 80)['access_status'],
                         'live')
        long_page = removed + 'About the job. Test the product. ' * 120
        self.assertEqual(self.read(job, job, long_page)['access_status'], 'live')


class RipplingJobListTests(unittest.TestCase):
    """A Rippling job link that opens the employer's job list is a removed posting."""
    JOB = 'https://ats.rippling.com/example-careers/jobs/885d1896-3610-428a-b008-9dcadfbbcc48'
    LIST = ('Job openings\n\nHere are our current job openings. Please click on the job title for more '
            'information, and apply from that page if you are interested.\n\n4 roles across all departments\n'
            + 'Senior Manager, Finance\nAtlanta, GA (Hybrid)\nView job\n' * 30)

    def read(self, resolved, body, title='Job openings | Example, Inc.'):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        reader = browser_reader.Reader(root / 'reader')
        page = dict(id=0, url=self.JOB, resolved_url=resolved, http_status=200, page_title=title, body=body,
                    read_at='2026-12-28T10:00:00+00:00', verified_navigation=True, connected=True)
        reader.cache[self.JOB] = dict(page=page, metadata=dict(id=0, readable=True, title=title, loc=''),
                                      audit=str(root))
        (root / 'audit').mkdir()
        return reader.source(dict(url=self.JOB, company='example-careers', title='QA Manager'), root / 'audit')

    def test_a_job_link_that_opens_the_job_list_is_a_removed_posting(self):
        source = self.read('https://ats.rippling.com/example-careers/jobs', self.LIST)
        self.assertEqual(source['access_status'], 'closed')
        self.assertEqual(source['closure_evidence']['quote'], 'Here are our current job openings.')
        self.assertEqual(source['job']['title'], 'QA Manager')

    def test_a_job_page_and_the_list_of_another_employer_stay_live(self):
        posting = 'QA Manager\nExample, Inc.\n' + 'Test the product and report the defects you find. ' * 30
        self.assertEqual(self.read(self.JOB, posting, 'QA Manager')['access_status'], 'live')
        self.assertEqual(self.read(self.JOB, self.LIST)['access_status'], 'live')
        self.assertEqual(self.read('https://ats.rippling.com/another-employer/jobs', self.LIST)['access_status'], 'live')

    def test_the_daily_link_check_closes_a_job_link_that_opens_the_job_list(self):
        row = dict(url=self.JOB, company='example-careers', title='QA Manager')
        def check(final, body):
            with mock.patch.object(verify.g, 'fetch_page', return_value=(200, final, body)):
                return verify.closure_evidence(row)
        proof = check('https://ats.rippling.com/example-careers/jobs', self.LIST)
        self.assertEqual((proof['posting_removed'], proof['quote']), (True, 'Here are our current job openings.'))
        # Some employers have no sentence above the list.
        self.assertEqual(check('https://ats.rippling.com/example-careers/jobs', 'Example\n10 roles across\nall departments')['quote'],
                         '10 roles across')
        self.assertIsNone(check(self.JOB, self.LIST))
        self.assertIsNone(check('https://ats.rippling.com/another-employer/jobs', self.LIST))
        self.assertIsNone(check('https://ats.rippling.com/example-careers/jobs', 'QA Manager. Test the product.'))

    def test_the_removal_notice_still_closes_the_posting(self):
        source = self.read('https://ats.rippling.com/example-careers/jobs',
                           'This job post is no longer available\n' + self.LIST)
        self.assertEqual((source['access_status'], source['closure_evidence']['quote']),
                         ('closed', 'This job post is no longer available'))


class WholePageTests(unittest.TestCase):
    """29-12-2026: the model called a full posting with no stated location a partial page."""

    def review(self, answers, access='live'):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        seen = []
        def attempt(source, *_arguments, **_options):
            seen.append(source.get('previous_validation_error'))
            return dict(access_status=answers[len(seen) - 1], bucket='check')
        with mock.patch.object(agent, 'classify_attempt', side_effect=attempt), mock.patch.object(agent, 'limit_reached', ''):
            value = agent.classify(dict(access_status=access, job={}), Path(tmp.name), None)
        return value['access_status'], seen, sorted(path.name for path in Path(tmp.name).rglob('error.txt'))

    def test_the_model_is_asked_once_more_when_it_calls_a_whole_page_partial(self):
        self.assertEqual(self.review(['partial', 'live']), ('live', [None, agent.WHOLE_PAGE], ['error.txt']))

    def test_a_page_that_is_not_one_posting_stays_partial_after_the_question(self):
        self.assertEqual(self.review(['partial', 'partial'])[:2], ('partial', [None, agent.WHOLE_PAGE]))

    def test_a_live_answer_and_a_partial_source_get_no_second_question(self):
        self.assertEqual(self.review(['live'])[:2], ('live', [None]))
        self.assertEqual(self.review(['partial'], access='partial')[:2], ('partial', [None]))


class CodexLimitTests(unittest.TestCase):
    """The run of 25-12-2026: Codex hit its usage limit, and 93 reviews were recorded as failed."""
    STDERR = ('WARNING: This thread is configured to ask a human for approval. `codex exec` runs '
              'non-interactively and immediately rejects approval requests it receives.\n')

    def attempt(self, events):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        audit = Path(tmp.name)
        def launcher(*_arguments, **_options):
            (audit / 'stdout.jsonl').write_text('\n'.join(json.dumps(event) for event in events))
            return mock.Mock(returncode=1, stderr='', stdout=json.dumps(
                {'status': 'error', 'changed': False, 'error': 'CLI exit 1: ' + self.STDERR}))
        with mock.patch.object(agent.subprocess, 'run', side_effect=launcher), mock.patch.object(agent, 'AGENT', 'luna'):
            return agent.classify_attempt(dict(access_status='live', job={}), audit, None, timeout=45)

    def test_a_codex_usage_limit_is_a_limit_and_not_a_failed_review(self):
        limit = 'You\u2019ve hit your usage limit. Upgrade to Pro or try again at Dec 26th, 2026 7:07 PM.'
        for events in ([{'type': 'turn.started'}, {'type': 'error', 'message': limit}],
                       [{'type': 'turn.failed', 'error': {'message': limit}}]):
            with self.subTest(events=events), self.assertRaises(agent.ClassifierLimit) as raised:
                self.attempt(events)
            self.assertIn('usage limit', str(raised.exception))

    def test_two_reviews_that_hit_the_limit_together_switch_the_model_once(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        together = threading.Barrier(2, timeout=10)
        def attempt(*_arguments, **_options):
            if agent.PROVIDER == 'codex':
                together.wait()
                raise agent.ClassifierLimit('usage limit')
            return {'bucket': 'clean'}
        def review(number):
            return agent.classify(dict(access_status='live', job={}), Path(tmp.name) / str(number), None)
        with mock.patch.multiple(agent, PROVIDER='codex', MODEL=agent.CODEX_MODEL, AGENT='luna', EFFORT=agent.EFFORT,
                                 CLAUDE_SHORT=agent.CLAUDE_SHORT, fallback_used=False, limit_reached=''), \
                mock.patch.object(agent, 'classify_attempt', side_effect=attempt), \
                mock.patch.object(agent.shutil, 'which', return_value='/usr/bin/claude'), \
                contextlib.redirect_stdout(io.StringIO()), ThreadPoolExecutor(2) as pool:
            values = list(pool.map(review, range(2)))
            self.assertEqual((values, agent.PROVIDER, agent.limit_reached), ([{'bucket': 'clean'}] * 2, 'claude', ''))

    def test_another_codex_error_is_a_failed_review(self):
        with self.assertRaises(ValueError) as raised:
            self.attempt([{'type': 'error', 'message': 'stream disconnected before completion'}])
        self.assertNotIsInstance(raised.exception, agent.ClassifierLimit)


class DeadlineTests(unittest.TestCase):
    def test_one_review_request_outlasts_every_limit_inside_it(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        failed = mock.Mock(returncode=1, stdout='', stderr='usage limit')
        with mock.patch.object(browser_reader.subprocess, 'run', return_value=failed) as run:
            with self.assertRaises(browser_reader.ReaderUnavailable):
                browser_reader.Reader(root / 'reader').extract([{'id': 0}], root / 'batch')
        reads = [call.kwargs['timeout'] for call in run.call_args_list]
        with mock.patch.object(agent.subprocess, 'run', side_effect=OSError('slow')) as run, \
                mock.patch.object(agent, 'limit_reached', ''):
            with self.assertRaises(ValueError):
                agent.classify(dict(access_status='live', job={}), root / 'audit', None)
        attempts = [call.kwargs['timeout'] for call in run.call_args_list]
        self.assertEqual((len(reads), len(attempts)), (2, 2))
        total = chrome_bridge.TIMEOUT + sum(reads) + sum(attempts)
        self.assertLessEqual(total, agent.REVIEW_TIMEOUT_SECONDS)
        self.assertLessEqual(agent.REVIEW_TIMEOUT_SECONDS, 330)


if __name__ == '__main__':
    unittest.main()
