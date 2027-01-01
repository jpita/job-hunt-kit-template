"""The daily confirmation uses new source content and never hides failures."""
import atexit
import os
import pathlib
import re
import sys
import tempfile

_root = tempfile.TemporaryDirectory(prefix="jobkit-tests-")
atexit.register(_root.cleanup)
_me = pathlib.Path(_root.name) / "me"
_me.mkdir()
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import scan_fixture
_values = {**scan_fixture.EXTRA, **scan_fixture.SEARCH,
           "ROLE_NOUN": "software QA", "TARGET_LABEL": "senior", "HOME_LABEL": "Brazil",
           "REVIEW_ACCEPTED_LOC": r"Portugal|Spain|Madrid|Barcelona|Lisbon|Porto"}
(_me / "search.py").write_text("".join(f"{k} = {v!r}\n" for k, v in _values.items()), encoding="utf-8")
scan_fixture.bind(_me)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import contextlib
import io
import itertools
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import scan_agent as agent
import scan_agent_state as state
import bodies
import judge
import marks
import report
import review_decisions
import rule_reports
import runlog
import scan_review as agent_review


@unittest.skipUnless(agent.LAUNCHER.exists(), 'job-classify skill is not installed')
class DailyConfirmationTests(unittest.TestCase):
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
            patch = mock.patch.object(obj, name, path)
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch.object(report, 'main')
        self.render = patch.start()
        self.addCleanup(patch.stop)
        self.shared = agent.shared_classifier()
        self.before = self.root / 'run' / 'before.json'
        agent.snapshot(self.before)
        self.url = 'https://jobs.lever.co/example/00000000-0000-0000-0000-000000000001'

    def add(self, url=None, *, title='Senior QA Engineer', loc='Remote LATAM', body=None,
            hard=None, closed='', cache=True):
        url = url or self.url
        job = dict(url=url, title=title, loc=loc, country='', remote=True,
                   body=body or f'Build automated software tests. {loc} hiring.')
        board = json.loads(self.board.read_text())
        board[url] = dict(company='example', title=title, loc=loc, blocked=hard or [],
                          check=[], date='2026-10-08', closed=closed)
        self.board.write_text(json.dumps(board))
        if cache:
            values = bodies.load()
            bodies.put(values, url, job)
            bodies.save(values)
        return job

    def output(self, source, bucket='clean'):
        decision = dict(bucket=bucket, access_status=source['access_status'],
                        location_eligible='no' if bucket == 'country' else 'yes',
                        software_qa='no' if bucket == 'notqa' else 'yes', arrangement='remote', legal_restriction=False,
                        reason='Software QA with explicitly advertised hiring scope.',
                        evidence_ids=list(self.shared.evidence_registry(source['job']))[:3])
        if bucket == 'closed':
            decision.update(location_eligible='unclear', software_qa='unclear', arrangement='unclear')
        if source['access_status'] == 'unread':
            decision.update(bucket='check', location_eligible='unclear', software_qa='unclear',
                            arrangement='unclear', evidence_ids=[])
        self.shared.validate(decision, source)
        return {**decision, 'category': agent_review.LABELS[decision['bucket']],
                'evidence': self.shared.resolve_evidence(decision, source), 'model': agent.MODEL,
                'effort': 'high', 'seconds': 1.0, 'usage': {'input_tokens': 100, 'output_tokens': 20}}

    def run_check(self, classifier=None, **options):
        with mock.patch.object(agent, 'classify', side_effect=classifier or (lambda source, *_: self.output(source))) as call, \
                contextlib.redirect_stdout(io.StringIO()):
            result = agent.run(self.before, **options)
        return result, call

    def test_remote_label_and_unsupported_quotes_stay_visible(self):
        label = "Remote United States"
        restriction = "You must reside in the United States."
        for quote, body, expected in [(label, label, "check"), (restriction, label, "check"),
                                      ("Must know Selenium", "Must know Selenium", "check"),
                                      (restriction, restriction, "country")]:
            decision = dict(bucket="country", location_eligible="no", arrangement="remote",
                            software_qa="yes", legal_restriction=False, evidence=[body],
                            reason=f'Location: "{quote}"')
            guarded = agent.guard_exclusion({"body": body}, decision)
            self.assertEqual(guarded["bucket"], expected)
            if expected == "check":
                self.assertEqual(guarded["location_eligible"], "unclear")

    def test_no_exclusion_from_title_alone(self):
        for bucket in ("notqa", "blocked", "onsite"):
            decision = dict(bucket=bucket, location_eligible="yes", arrangement="unclear",
                            software_qa="unclear", legal_restriction=False, evidence=["Manual QA Tester"],
                            reason='"Manual QA Tester"')
            guarded = agent.guard_exclusion({"body": "Testing web applications."}, decision)
            self.assertEqual(guarded["bucket"], "check")

    def test_hybrid_does_not_exclude_or_guess_on_restrictions(self):
        import hybrid_review
        job = dict(title="Senior QA Engineer", loc="Remote / Brazil",
                   body="Automated tests with Selenium. " * 40)
        source = dict(access_status="live", job=job)
        shared = agent.shared_classifier()
        self.assertEqual(hybrid_review.shortlist(source, shared)["bucket"], "clean")
        for extra in ("Must reside in the United States.", "Visa sponsorship required.",
                      "Hybrid in Sao Paulo", "Applications closed", "Security check"):
            self.assertIsNone(hybrid_review.shortlist(dict(source, job=dict(job, body=job["body"]+extra)), shared))
        self.assertIsNone(hybrid_review.shortlist(dict(source, job=dict(job, loc="Remote US")), shared))
        self.assertIsNone(hybrid_review.shortlist(dict(source, access_status="partial"), shared))

    def test_hybrid_retries_incomplete_or_conflicting_metadata_in_chrome(self):
        import hybrid_review
        url = "https://example.breezy.hr/p/000000000000-senior-automation-qa-engineer"
        row = dict(url=url, title="Senior Automation QA Engineer")
        metadata = {"@type":"JobPosting", "title":row["title"], "description":"Web automation. " * 80,
                    "jobLocation":{"address":{"addressCountry":"MX"}}, "jobLocationType":"TELECOMMUTE"}
        page = '<script type="application/ld+json">' + json.dumps(metadata) + "</script>"
        with tempfile.TemporaryDirectory() as tmp:
            for status, final, text in [(200,url,page+"Mexico / Argentina / Brazil"),
                                        (200,url,page+"Applications closed"), (403,url,page),
                                        (200,url+"/other",page), (200,url,"Please wait")]:
                with mock.patch("google_scan.fetch_page", return_value=(status,final,text)):
                    self.assertIsNone(hybrid_review.fetch(row, Path(tmp)))
            with mock.patch("google_scan.fetch_page", return_value=(200,url,page+"Remote Mexico")):
                self.assertEqual(hybrid_review.fetch(row, Path(tmp))["reader"], "Public posting")

    def test_unchanged_backlog_does_not_call_model(self):
        self.add()
        self.run_check()
        agent.snapshot(self.before)
        saved = marks.F.read_bytes(), review_decisions.F.read_bytes()
        result, call = self.run_check()
        call.assert_not_called()
        self.assertEqual(result['pending'], 0)
        self.assertEqual((marks.F.read_bytes(), review_decisions.F.read_bytes()), saved)

    def test_new_misclassified_job_is_promoted_and_same_content_reuses_review(self):
        job = self.add(title='Analista de Testes/Qualidade – Sênior', hard=['location: United States'])
        result, call = self.run_check()
        self.assertEqual(call.call_count, 1)
        self.assertEqual(result['corrected'], 1)
        self.assertEqual(report.load()[0]['bucket'], 'clean')
        self.assertEqual(judge.judge(job)[0], 'clean')
        self.assertEqual(review_decisions.match(job)['reasoning_effort'], 'high')
        self.assertEqual(judge.judge(job, use_reviews=False)[0], 'check')
        self.render.assert_not_called()
        result, call = self.run_check()
        call.assert_not_called()
        self.assertEqual(result['cached'], 1)

    PAGE = 'Back to jobs Senior QA Engineer Apply Build automated software tests. Remote LATAM hiring. Submit application'

    def run_with_page(self, text, classifier=None, **options):
        """A review that reads the posting page, as the Chrome reader does, and not the scan text.

        text: the page text, or a function that gives the page text of a row.
        """
        def read(row, *_arguments, **_options):
            return {'input_type': 'evidence', 'access_status': 'live', 'reader': 'Google Chrome (isolated)',
                    'job': dict(url=row['url'], title=f"Job Application for {row['title']} at example",
                                company='example', loc='', country='', remote=True,
                                body=text(row) if callable(text) else text)}
        with mock.patch.object(agent, 'prepare_source', side_effect=read) as reader:
            result, call = self.run_check(classifier, **options)
        return result, call, reader

    def next_day(self, **scan):
        agent.snapshot(self.before)
        return self.add(**scan)

    def test_a_job_reviewed_from_its_page_is_not_queued_when_the_scan_saves_its_own_text(self):
        scan = self.add()
        result, call, reader = self.run_with_page(self.PAGE)
        self.assertEqual((call.call_count, reader.call_count, result['reviewed']), (1, 1, 1))
        saved = review_decisions.load()[self.url]
        self.assertEqual(saved['scan_fingerprints'], [review_decisions.fingerprint(scan)])
        self.assertNotEqual(saved['fingerprint'], review_decisions.fingerprint(scan))
        for _day in range(3):
            self.next_day()
            result, call, reader = self.run_with_page(self.PAGE)
            self.assertEqual((call.call_count, reader.call_count), (0, 0))
            self.assertEqual((result['reviewed'], result['cached'], result['pending']), (0, 0, 0))
            row = report.load()[0]
            self.assertEqual(row['bucket'], 'clean')
            self.assertNotIn('refresh', ' '.join(row['soft']))
        self.assertEqual(state.load(), {})

    def test_an_edit_of_a_reviewed_job_is_still_reviewed_again(self):
        self.add()
        self.run_with_page(self.PAGE)
        self.next_day(loc='Remote Germany', body='Changed: software QA for candidates in Germany only.')
        result, call, reader = self.run_with_page(self.PAGE.replace('LATAM', 'Germany'),
                                                  lambda source, *_: self.output(source, 'country'))
        self.assertEqual((call.call_count, reader.call_count, result['archived']), (1, 1, 1))

    def test_a_review_saved_before_this_change_is_settled_by_one_page_read(self):
        scan = self.add()
        self.run_with_page(self.PAGE)
        store = review_decisions.load()
        del store[self.url]['scan_fingerprints']
        review_decisions.F.write_text(json.dumps(store))
        self.next_day()
        self.assertIn('refresh', ' '.join(report.load()[0]['soft']))
        result, call, reader = self.run_with_page(self.PAGE)
        self.assertEqual((call.call_count, reader.call_count, result['cached']), (0, 1, 1))
        self.assertEqual(review_decisions.load()[self.url]['scan_fingerprints'],
                         [review_decisions.fingerprint(scan)])
        self.assertNotIn('refresh', ' '.join(report.load()[0]['soft']))
        self.next_day()
        result, call, reader = self.run_with_page(self.PAGE)
        self.assertEqual((call.call_count, reader.call_count, result['cached']), (0, 0, 0))

    def test_a_review_saved_before_this_change_is_reviewed_again_when_the_page_changed(self):
        self.add()
        self.run_with_page(self.PAGE)
        store = review_decisions.load()
        del store[self.url]['scan_fingerprints']
        review_decisions.F.write_text(json.dumps(store))
        self.next_day()
        result, call, reader = self.run_with_page(self.PAGE + ' New: weekly on-call.')
        self.assertEqual((call.call_count, reader.call_count, result['cached']), (1, 1, 0))
        self.next_day()
        result, call, reader = self.run_with_page(self.PAGE + ' New: weekly on-call.')
        self.assertEqual((call.call_count, reader.call_count), (0, 0))

    # The board gives the description alone. The posting page wraps it in its own buttons.
    TEXT = ('Build automated software tests for the payments platform with Playwright and Python. '
            'Own the release checks for the mobile apps and the public API. Work with the product '
            'engineers to find defects before a release, and report the test results every week.')
    GERMANY = TEXT + ' Candidates must reside in Germany. This role hires in Germany only.'

    def posting(self, number=1, **changes):
        """One job as the board API gives it."""
        return {**dict(url=self.url[:-1] + str(number), title='Senior QA Engineer', loc='Remote LATAM', country='',
                       remote=True, body=self.TEXT, pay='', posted='2026-10-01'), **changes}

    def board_read(self, *jobs):
        """The board scan, which saves the board's own text of every job it lists."""
        import scan
        companies = self.root / 'companies.txt'
        companies.write_text('lever:example\n')
        with mock.patch.multiple(scan, SEEN=self.board, BOARD_LOG=self.root / 'boards-read.json',
                                 COMPANIES=companies), \
                mock.patch.dict(scan.SOURCES, {'lever': lambda _slug: [dict(job) for job in jobs]}), \
                mock.patch.object(scan.salary_rates, 'refresh'), mock.patch.object(scan.salary_boards, 'observe'), \
                mock.patch.object(scan.salary_boards, 'save'), mock.patch.object(sys, 'argv', ['scan.py']), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            scan.main()

    def page(self, row):
        """The posting page of a row, as Chrome reads it."""
        saved = bodies.load()[row['url']]
        return f"Back to jobs {saved['title']} {saved['loc']} Apply {saved['body']} Submit application"

    def by_place(self, source, *_):
        if 'Technician' in source['job']['title']:
            return self.output(source, 'notqa')
        return self.output(source, 'country' if 'Germany only' in source['job']['body'] else 'clean')

    def daily_run(self, *jobs, **options):
        """One daily run: the snapshot, the board scan, then the review that reads pages."""
        agent.snapshot(self.before)
        self.board_read(*jobs)
        return self.run_with_page(self.page, self.by_place, **options)

    def as_saved_before_the_scan_text_was_kept(self, url, evidence=None):
        """The state an older review left: it knew the page text only, and saved it over the scan text."""
        store = review_decisions.load()
        item = store[url]
        del item['scan_fingerprints']
        if evidence:
            item['evidence'] = evidence
        cache = bodies.load()
        row = dict(url=url)
        cache[url] = dict(cache[url], title=f"Job Application for {cache[url]['title']} at example", loc='',
                          body=self.page(row))
        bodies.save(cache)
        item['fingerprint'] = review_decisions.fingerprint(bodies.as_job(url, cache[url]))
        review_decisions.F.write_text(json.dumps(store))
        board = json.loads(self.board.read_text())
        board[url].update(title=cache[url]['title'], loc='')
        self.board.write_text(json.dumps(board))
        self.assertEqual(review_decisions.fingerprint(bodies.as_job(url, cache[url])), item['fingerprint'])

    def row(self, url=None):
        return next(r for r in report.load() if r['url'] == (url or self.url))

    def test_a_page_review_leaves_the_scan_text_and_the_title_as_the_scan_saved_them(self):
        job = self.posting()
        result, call, reader = self.daily_run(job)
        self.assertEqual((call.call_count, reader.call_count, result['reviewed']), (1, 1, 1))
        saved = bodies.load()[self.url]
        self.assertEqual((saved['title'], saved['loc'], saved['body']), (job['title'], job['loc'], job['body']))
        board = json.loads(self.board.read_text())[self.url]
        self.assertEqual((board['title'], board['loc']), (job['title'], job['loc']))
        self.assertEqual(self.row()['title'], job['title'])
        review = review_decisions.load()[self.url]
        self.assertNotEqual(review['fingerprint'], review_decisions.fingerprint(job))
        self.assertEqual(review['scan_fingerprints'], [review_decisions.fingerprint(job)])

    def test_the_weekly_board_read_starts_no_second_review_of_a_reviewed_job(self):
        job = self.posting()
        self.daily_run(job)
        for _week in range(3):
            result, call, reader = self.daily_run(job)
            self.assertEqual((call.call_count, reader.call_count, result['pending']), (0, 0, 0))
            self.assertEqual(self.row()['bucket'], 'clean')
            self.assertNotIn('refresh', ' '.join(self.row()['soft']))
        self.assertEqual(state.load(), {})

    def test_an_older_review_of_the_page_stands_when_the_board_saves_its_own_text(self):
        job = self.posting()
        self.daily_run(job)
        self.as_saved_before_the_scan_text_was_kept(self.url)
        result, call, reader = self.daily_run(job)
        self.assertEqual((call.call_count, reader.call_count, result['pending']), (0, 0, 0))
        self.assertEqual(review_decisions.load()[self.url]['scan_fingerprints'], [review_decisions.fingerprint(job)])
        self.assertEqual(self.row()['bucket'], 'clean')
        self.assertNotIn('refresh', ' '.join(self.row()['soft']))
        # The board read also puts the board's title and location back in the row and in the saved text.
        row, saved = json.loads(self.board.read_text())[self.url], bodies.load()[self.url]
        self.assertEqual((row['title'], row['loc'], saved['title'], saved['loc']),
                         (job['title'], job['loc'], job['title'], job['loc']))

    def test_an_older_positive_review_takes_its_first_scan_text_when_its_quotes_are_in_it(self):
        job = self.posting()
        self.daily_run(job)
        store = review_decisions.load()
        # As an older review left it: the page text only, and no record of a scan text.
        del store[self.url]['scan_fingerprints']
        store[self.url].update(fingerprint='the page text of an older review',
                               evidence=['Build automated software tests for the payments platform', 'Senior QA Engineer'])
        review_decisions.F.write_text(json.dumps(store))
        self.assertIn('refresh', ' '.join(self.row()['soft']))
        result, call, reader = self.daily_run(job)
        self.assertEqual((call.call_count, reader.call_count, result['pending']), (0, 0, 0))
        self.assertEqual(review_decisions.load()[self.url]['scan_fingerprints'], [review_decisions.fingerprint(job)])
        self.assertEqual(self.row()['bucket'], 'clean')
        self.assertNotIn('refresh', ' '.join(self.row()['soft']))
        # From now on the review has a scan text, so a new line in the posting means a new review.
        result, call, reader = self.daily_run(dict(job, body=job['body'] + ' New: on-call duty each month.'))
        self.assertEqual((call.call_count, result['reviewed']), (1, 1))

    def test_an_older_review_is_done_again_when_the_board_text_holds_a_line_the_review_did_not_read(self):
        job = self.posting()
        self.daily_run(job)
        self.as_saved_before_the_scan_text_was_kept(self.url)
        edited = dict(job, body=job['body'] + ' New: three days each week in the Berlin office.')
        result, call, reader = self.daily_run(edited)
        self.assertEqual((call.call_count, reader.call_count, result['reviewed']), (1, 1, 1))

    def test_an_exclusion_in_the_queue_is_settled_with_no_review_while_its_quotes_are_in_the_posting(self):
        job = self.posting(loc='Remote Germany', body=self.GERMANY)
        self.daily_run(job)
        self.assertEqual(self.row()['bucket'], 'luna_filtered')
        store = review_decisions.load()
        store[self.url].update(scan_fingerprints=[], fingerprint='the page text of an older review',
                               evidence=['Candidates must reside in Germany.', 'Senior QA Engineer'])
        review_decisions.F.write_text(json.dumps(store))
        state.save({self.url: dict(url=self.url, status='pending', reason=agent.AWAITING,
                                   queued='2026-12-27T06:00:00+00:00')})
        self.assertTrue(self.row()['agent_pending'])
        result, call, reader = self.daily_run(job)
        self.assertEqual((call.call_count, reader.call_count, result['pending']), (0, 0, 0))
        self.assertEqual(self.row()['bucket'], 'luna_filtered')
        self.assertFalse(self.row().get('agent_pending'))
        self.assertEqual(review_decisions.load()[self.url]['scan_fingerprints'], [review_decisions.fingerprint(job)])

    def test_an_exclusion_is_reviewed_again_when_a_quoted_line_leaves_the_posting(self):
        job = self.posting(loc='Remote Germany', body=self.GERMANY)
        self.daily_run(job)
        store = review_decisions.load()
        store[self.url]['evidence'] = ['Candidates must reside in Germany.', 'Senior QA Engineer']
        review_decisions.F.write_text(json.dumps(store))
        opened = dict(job, loc='Remote LATAM', body=self.TEXT + ' Open to candidates in Latin America.')
        result, call, reader = self.daily_run(opened)
        self.assertEqual((call.call_count, result['recovered']), (1, 1))
        self.assertEqual(self.row()['bucket'], 'clean')

    def test_an_exclusion_with_a_changed_line_keeps_its_result_while_the_quotes_stay(self):
        job = self.posting(loc='Remote Germany', body=self.GERMANY)
        self.daily_run(job)
        store = review_decisions.load()
        store[self.url]['evidence'] = ['Candidates must reside in Germany.', 'Senior QA Engineer']
        review_decisions.F.write_text(json.dumps(store))
        result, call, reader = self.daily_run(dict(job, body=self.GERMANY + ' We added a new benefit: a gym pass.'))
        self.assertEqual((call.call_count, reader.call_count, result['pending']), (0, 0, 0))
        self.assertEqual(self.row()['bucket'], 'luna_filtered')

    def test_a_positive_review_that_no_run_saw_change_is_queued_and_not_left_flagged(self):
        job = self.posting()
        self.daily_run(job)
        self.board_read(dict(job, body=job['body'] + ' New: three days each week in the Berlin office.'))
        self.assertIn('refresh', ' '.join(self.row()['soft']))
        agent.snapshot(self.before)
        result, call, reader = self.run_with_page(self.page, self.by_place)
        self.assertEqual((call.call_count, result['reviewed'], result['pending']), (1, 1, 0))
        self.assertNotIn('refresh', ' '.join(self.row()['soft']))

    def test_a_repost_with_the_same_text_takes_the_review_of_the_first_link(self):
        first = self.posting(loc='Remote Germany', body=self.GERMANY)
        self.daily_run(first)
        repost = self.posting(2, loc='Remote Germany', body=self.GERMANY)
        result, call, reader = self.daily_run(first, repost)
        self.assertEqual((call.call_count, reader.call_count, result['pending']), (0, 0, 0))
        self.assertEqual(self.row(repost['url'])['bucket'], 'luna_filtered')
        self.assertEqual(marks.load()[repost['url']]['state'], 'luna_filtered')
        self.assertEqual(review_decisions.load()[repost['url']]['same_text_as'], first['url'])

    def test_a_new_link_with_another_location_gets_its_own_review(self):
        first = self.posting(loc='Remote Germany', body=self.GERMANY)
        self.daily_run(first)
        other = self.posting(2, loc='Remote LATAM', body=self.GERMANY)
        result, call, reader = self.daily_run(first, other)
        self.assertEqual((call.call_count, result['reviewed']), (1, 1))

    def test_a_new_job_is_reviewed_before_a_second_look_at_a_reviewed_job(self):
        old = self.posting()
        self.daily_run(old)
        edited = dict(old, body=old['body'] + ' New: three days each week in the Berlin office.')
        new = self.posting(2, title='Staff QA Engineer')
        reviewed = []
        def classify(source, *_):
            reviewed.append(source['job']['url'])
            return self.output(source)
        agent.snapshot(self.before)
        self.board_read(edited, new)
        result, _, _ = self.run_with_page(self.page, classify, limit=1)
        self.assertEqual((reviewed, result['pending']), ([new['url']], 1))

    def test_an_exclusion_the_older_quote_check_turned_down_is_judged_again_once(self):
        job = self.posting(loc='Remote Germany', body=self.GERMANY)
        self.daily_run(job)
        store = review_decisions.load()
        store[self.url].update(bucket='check', reason=agent.NO_QUOTE + ' Check eligibility and role scope.')
        del store[self.url]['quote_rule']
        review_decisions.F.write_text(json.dumps(store))
        marks.set_fields(self.url, state='')
        result, call, reader = self.daily_run(job)
        self.assertEqual((call.call_count, result['archived']), (1, 1))
        self.assertEqual(review_decisions.load()[self.url]['quote_rule'], agent.QUOTE_RULE)
        store = review_decisions.load()
        store[self.url].update(bucket='check', reason=agent.NO_QUOTE + ' Check eligibility and role scope.')
        review_decisions.F.write_text(json.dumps(store))
        result, call, reader = self.daily_run(job)
        self.assertEqual((call.call_count, result['pending']), (0, 0))

    HARDWARE = ('Own the integration and test of flight motors and actuators in our clean room. '
                'Develop test automation and data acquisition for motor test stands. ' * 3)

    def hardware_verdict(self, source, *_):
        verdict = self.output(source, 'notqa')
        verdict['reason'] = 'Hardware test role: "integration and test of flight motors and actuators"'
        return verdict

    def test_a_quoted_wrong_role_verdict_stands_when_the_posting_names_test_tools(self):
        for body in (self.HARDWARE, self.HARDWARE + ' Selenium and Playwright are a plus.'):
            job = dict(title='Integration & Test Engineer II', loc='Example City, CA', body=body)
            decision = dict(bucket='notqa', location_eligible='unclear', arrangement='onsite', software_qa='no',
                            legal_restriction=False,
                            reason='"integration and test of flight motors and actuators"')
            self.assertEqual(agent.guard_exclusion(job, decision), decision)
            self.assertEqual(agent.review_conflict(job, decision), '')

    def test_a_wrong_role_verdict_with_no_posting_quote_keeps_a_software_qa_job_visible(self):
        job = dict(title='Senior QA Engineer', loc='Remote LATAM', body=self.TEXT + ' Selenium test automation.')
        for reason in ('Not a software QA role.', 'Hardware role: "bench testing of motors and actuators"'):
            decision = dict(bucket='notqa', location_eligible='yes', arrangement='remote', software_qa='no',
                            legal_restriction=False, reason=reason)
            guarded = agent.guard_exclusion(job, decision)
            self.assertEqual((guarded['bucket'], guarded['software_qa']), ('check', 'unclear'))

    def test_a_role_the_removed_tool_rule_put_back_is_judged_again_once(self):
        job = self.posting(title='Integration & Test Engineer II', loc='', body=self.HARDWARE)
        self.daily_run(job)
        store = review_decisions.load()
        store[self.url].update(bucket='check', reason=agent.ROLE_OVERRIDE, location_eligible='unclear')
        review_decisions.F.write_text(json.dumps(store))
        marks.set_fields(self.url, state='')
        agent.snapshot(self.before)
        self.board_read(job)
        result, call, reader = self.run_with_chrome(self.hardware_verdict)
        self.assertEqual((call.call_count, reader.call_count, result['archived']), (1, 0, 1))
        self.assertEqual(self.row()['bucket'], 'luna_filtered')
        agent.snapshot(self.before)
        self.board_read(job)
        result, call, reader = self.run_with_chrome(self.hardware_verdict)
        self.assertEqual((call.call_count, result['pending']), (0, 0))

    def test_the_quote_check_reads_the_words_and_not_the_spacing_case_or_punctuation(self):
        def guard(bucket, reason, body, **fields):
            decision = dict(bucket=bucket, location_eligible='no', arrangement='onsite', software_qa='no',
                            legal_restriction=True, evidence=['another line of the posting'], reason=reason, **fields)
            return agent.guard_exclusion({'title': 'Test Engineer', 'body': body}, decision)['bucket']
        clearance = 'Security Clearance:  Active Top Secret Clearance is required,\nwith a polygraph.'
        for bucket, reason, body, expected in [
                ('blocked', 'It says "Active Top Secret clearance is required, with a polygraph".', clearance, 'blocked'),
                ('blocked', 'Requires “Active TS/SCI with Polygraph,” to start.', 'Active TS/SCI with polygraph', 'blocked'),
                ('blocked', 'It says "U.S. citizenship is required for this role."',
                 'Note: U.S. citizenship is required for this role.', 'blocked'),
                ('blocked', 'It says "Active Top Secret clearance is required".', 'No clearance is needed.', 'check'),
                ('blocked', 'It says "Must know Selenium and Python".', 'Must know Selenium and Python', 'check'),
                ('notqa', 'Hardware work: "integration of warheads ... with missile airframes".',
                 'Leads the integration of warheads and seekers with missile airframes.', 'notqa'),
                ('notqa', 'Hardware work: "integration of warheads ... with rocket motors".',
                 'Leads the integration of warheads and seekers with missile airframes.', 'check'),
                ('notqa', 'The role is "Test Engineer".', 'Test Engineer', 'check'),
                ('onsite', 'The posting says "Hybrid".', 'Location Type: Hybrid', 'onsite'),
                ('onsite', r'The posting states "Location Type\n\nOn-site".', 'Location Type\n\nOn-site', 'onsite'),
                ('onsite', 'The posting says "Remote".', 'Location Type: Remote', 'check'),
                ('country', 'It says "Our partner is looking for a QA Engineer based in India."',
                 'Our partner is looking for a QA Engineer based in India.', 'country'),
                ('country', 'It says "Candidates must reside in the United States".',
                 'Our partner is looking for a QA Engineer based in the United States. '
                 'Candidates must reside in the United States.', 'country'),
                ('country', 'It says "Must be physically located in Malaysia".',
                 'Must be physically located in Malaysia and use a local connection.', 'country'),
                ('country', 'It says "Remote United States".', 'Remote United States', 'check')]:
            with self.subTest(reason=reason):
                self.assertEqual(guard(bucket, reason, body), expected)

    def test_an_exclusion_stands_on_the_place_that_the_posting_names(self):
        perk = ' We offer home office equipment, and most of us work from home.'
        def guard(loc, reason, body, arrangement='onsite', bucket='country'):
            return agent.guard_exclusion({'title': 'QA Engineer', 'loc': loc, 'body': body},
                                         dict(bucket=bucket, location_eligible='no', arrangement=arrangement, software_qa='yes',
                                              legal_restriction=False, reason=reason))['bucket']
        for loc, reason, body, arrangement, expected in [
                ('Hybrid / Bengaluru, India', 'The job is in Bengaluru.', 'Test the product.' + perk, 'onsite', 'country'),
                ('Noida, India', 'No remote offer.', 'Test on remote/cloud devices.', 'unclear', 'country'),
                ('Pune, India', 'No remote offer.', 'We are a fully remote team.', 'unclear', 'check'),
                ('Remote / Canada', 'It says "open to candidates located anywhere in Canada for this position".',
                 'We are open to candidates located anywhere in Canada for this position.', 'remote', 'country'),
                ('Remote / Canada', 'Only Canada.', 'We hire in Canada.', 'remote', 'check'),
                ('Remote / Canada', 'It says "open to candidates located anywhere in Canada for this position".',
                 'Test the product.', 'remote', 'check'),
                ('Remote', 'It says "three years of experience testing web applications with Selenium".',
                 'Three years of experience testing web applications with Selenium.', 'remote', 'check'),
                ('Remote', 'It says "Join us to test web applications and mobile products remotely".',
                 'Join us to test web applications and mobile products remotely.', 'remote', 'check'),
                ('Remote', 'It says "Our customers include large banks based in Germany and France".',
                 'Our customers include large banks based in Germany and France.', 'remote', 'check'),
                ('Remote', 'It says "This remote role covers testing of web, API and mobile applications".',
                 'This remote role covers testing of web, API and mobile applications.', 'remote', 'check'),
                ('Remote', 'It says "The salary range for applicants based in the United States is $100,000".',
                 'The salary range for applicants based in the United States is $100,000.', 'remote', 'check'),
                ('Remote', 'It says "We are hiring remote engineers in Argentina and Colombia for this team".',
                 'We are hiring remote engineers in Argentina and Colombia for this team.', 'remote', 'check'),
                ('Remote', 'It says "Candidates must reside in Argentina to apply for this remote role".',
                 'Candidates must reside in Argentina to apply for this remote role.', 'remote', 'country'),
                ('Remote', 'It says "This remote position is based in Montréal and supports the QA team".',
                 'This remote position is based in Montréal and supports the QA team.', 'remote', 'country'),
                ('Remote', 'It says "This remote position is based in Irvine, CA and supports the QA team".',
                 'This remote position is based in Irvine, CA and supports the QA team.', 'remote', 'country'),
                ('Hybrid', 'Hybrid role in Japan.',
                 'Holidays: every national holiday (in Japan). Work in the office.', 'onsite', 'country'),
                ('Hybrid', 'Hybrid role in Japan.',
                 'Work in the office.', 'onsite', 'check'),
                ('Hybrid', 'Hybrid role in Japan.',
                 'National holidays (in Japan). We also have a team in Brazil.', 'onsite', 'check'),
                ('Remote / 00000 Canadian Headquarters', 'Vancouver only.',
                 'The successful candidate is needed to be in the greater Vancouver, BC area.', 'onsite', 'country'),
                ('Remote / Monaco', 'Monaco only.',
                 'Requirements\nLocation: Physically located in Monaco.\nTest the app.', 'remote', 'country'),
                ('Remote / Canada', 'Canada only.',
                 'This is a 3 month contract, located in Ontario Canada.', 'remote', 'country'),
                ('Remote / Canada', 'Canada only.',
                 'We are a company based in Toronto, Canada.', 'remote', 'check'),
                ('Remote / Brazil', 'Canada only.',
                 'This role is based in Toronto, Canada.', 'remote', 'check'),
                ('Remote / United States', 'It says "keep a home base in the country you\'re hired in".',
                 'You need to keep a home base in the country you\'re hired in.', 'remote', 'country'),
                ('Remote, USA', 'It says "This role is remote across the U.S., with hybrid options near our New York City offices".',
                 'This role is remote across the U.S., with hybrid options near our New York City offices.', 'remote', 'country'),
                ('Hybrid', 'Hybrid role in Japan.',
                 'We serve customers in Japan. Work in the office.', 'onsite', 'check'),
                ('Remote / Canada', 'Canada only.',
                 'This role is remote within Canada, Brazil or Mexico.', 'remote', 'check'),
                ('Remote', 'It says "keep a home base in the country you\'re hired in".',
                 'You need to keep a home base in the country you\'re hired in.', 'remote', 'check'),
                ('Remote', 'It says "Our offices are located in London and New York".',
                 'Our offices are located in London and New York.', 'remote', 'check'),
                ('Remote / Canada', 'Canada only.', 'This role is based in our Toronto offices.', 'remote', 'country'),
                ('Remote / Canada', 'Canada only.', 'This role is based in our office in Toronto.', 'remote', 'country'),
                ('', 'Abroad.', 'Test the product.', 'onsite', 'check'),
                ('Office Two', 'Abroad.', 'Test the product.', 'onsite', 'check'),
                ('São Paulo, Brazil', 'Outside the scope.', 'Test the product.', 'onsite', 'check')]:
            with self.subTest(loc=loc, reason=reason):
                self.assertEqual(guard(loc, reason, body, arrangement), expected)
        lab = 'Practical experience working with laboratory equipment such as oscilloscopes, multimeters, and power supplies.'
        self.assertEqual(guard('', f'Hardware: "{lab.replace("working ", "")}"', lab, bucket='notqa'), 'notqa')
        self.assertEqual(guard('', 'Hardware: "Design new radio hardware and lead the laboratory team at night".', lab, bucket='notqa'), 'check')

    def test_an_offer_that_can_include_you_outweighs_an_exclusion(self):
        # Another test module can have loaded settings with no region first.
        region = re.compile(r'(?:work from|based in)\b[^.\n]{0,40}\bEurope(?:an Union)?\b', re.I)
        patched = mock.patch.object(agent.places, 'REGION_WORK', region)
        patched.start()
        self.addCleanup(patched.stop)
        decision = dict(bucket='country', location_eligible='no', arrangement='remote')
        for loc, body, kept in [('Remote / Canada', 'Test the product.', True),
                                ('Remote / Canada', 'This remote job hires candidates from anywhere in the world.', False),
                                ('Remote / Brazil', 'Test the product.', False),
                                ('Budapest', 'Work from the European Union region is required.', False)]:
            with self.subTest(loc=loc, body=body):
                self.assertEqual(agent.review_conflict({'loc': loc, 'body': body}, decision) == '', kept)
        for loc, body, other in [('Remote / Argentina', 'Candidates must be citizens with security clearance.', dict(bucket='blocked')),
                                 ('Bengaluru', 'You support customers based in Europe.', dict(arrangement='onsite'))]:
            with self.subTest(loc=loc, body=body):
                self.assertEqual(agent.review_conflict({'loc': loc, 'body': body}, dict(decision, **other)), '')

    def run_with_chrome(self, classifier=None, **options):
        """The daily review step. Chrome reads the posting page when the saved text does not settle the job."""
        def read(row, *_arguments, **_options):
            return {'input_type': 'evidence', 'access_status': 'live', 'reader': 'Google Chrome (isolated)',
                    'read_at': '2026-12-28T10:00:00+00:00',
                    'job': dict(url=row['url'], title=f"Job Application for {row['title']} at example",
                                company='example', loc='', country='', remote=True, body=self.page(row))}
        with mock.patch.object(agent, 'browser_source', side_effect=read) as page, \
                mock.patch.dict(os.environ, {'JOBKIT_REVIEW_MODE': 'agent'}):
            result, call = self.run_check(classifier, use_browser=True, **options)
        return result, call, page

    def excluded_by_the_rules(self, number=1):
        job = self.posting(number, title='Hardware Test Technician', loc='United States', body=self.GERMANY)
        agent.snapshot(self.before)
        self.board_read(job)
        self.assertTrue(self.row(job['url'])['hard'])
        return job

    def test_a_job_the_rules_exclude_is_confirmed_from_its_saved_text_with_no_page_read(self):
        job = self.excluded_by_the_rules()
        result, call, page = self.run_with_chrome(self.by_place)
        self.assertEqual((call.call_count, page.call_count), (1, 0))
        self.assertEqual((result['reviewed'], result['archived'], result['no_page_read'], result['pending']), (1, 1, 1, 0))
        self.assertEqual(self.row()['bucket'], 'luna_filtered')
        review = review_decisions.load()[self.url]
        self.assertEqual((review['reader'], review['location_page_checked']), (agent.SAVED_TEXT, False))
        self.assertEqual(review['fingerprint'], review_decisions.fingerprint(job))
        agent.snapshot(self.before)
        self.board_read(job)
        result, call, page = self.run_with_chrome(self.by_place)
        self.assertEqual((call.call_count, page.call_count, result['pending']), (0, 0, 0))

    def excluded_jobs(self, count):
        jobs = [self.posting(number, title=f'Hardware Test Technician, team {number}', loc='United States',
                             body=self.GERMANY + f'\nYou join team {number}.') for number in range(1, count + 1)]
        agent.snapshot(self.before)
        self.board_read(*jobs)
        self.assertTrue(all(self.row(job['url'])['hard'] for job in jobs))
        return jobs

    def test_saved_text_reviews_of_the_next_jobs_run_at_the_same_time(self):
        import threading
        jobs = self.excluded_jobs(4)
        two_in_flight = threading.Barrier(2, timeout=10)
        def classify(source, *_):
            two_in_flight.wait()
            return self.by_place(source)
        result, call, page = self.run_with_chrome(classify)
        self.assertEqual((call.call_count, page.call_count), (4, 0))
        self.assertEqual((result['reviewed'], result['no_page_read'], result['pending']), (4, 4, 0))
        reviews = review_decisions.load()
        self.assertEqual([reviews[job['url']]['bucket'] for job in jobs], ['notqa'] * 4)

    def test_saved_text_reviews_fill_the_pause_between_two_page_reads(self):
        self.assertEqual(agent.fill_page_gaps(list('abcdefgh'), set('cdefgh'), share=2), list('acdbefgh'))
        self.assertEqual(agent.fill_page_gaps(list('abcd'), set()), list('abcd'))
        self.assertEqual(agent.fill_page_gaps(list('abcd'), set('abcd')), list('abcd'))
        self.assertEqual(agent.fill_page_gaps(list('abcd'), set('d')), list('adbc'))
        open_jobs = [self.posting(number, title=f'Senior QA Engineer, group {number}',
                                  body=self.TEXT + f'\nYou join group {number}.') for number in (1, 2)]
        excluded = [self.posting(number, title=f'Hardware Test Technician, team {number}', loc='United States',
                                 body=self.GERMANY + f'\nYou join team {number}.') for number in range(3, 8)]
        agent.snapshot(self.before)
        self.board_read(*open_jobs, *excluded)
        with mock.patch.object(agent, 'persist', wraps=agent.persist) as saved:
            result, call, page = self.run_with_chrome(self.by_place)
        self.assertEqual((result['reviewed'], result['no_page_read'], page.call_count), (7, 5, 2))
        pages = {job['url'] for job in open_jobs}
        order = ['page' if call.args[0] in pages else 'saved' for call in saved.call_args_list]
        self.assertEqual(order, ['page', 'saved', 'saved', 'saved', 'saved', 'page', 'saved'])

    def failed_reviews(self, shot, numbers=(1, 2), failing=('2',), **options):
        """Jobs whose pages Chrome read. The review of each failing job fails."""
        import browser_reader
        jobs = [self.posting(number, title=f'Senior QA Engineer, group {number}',
                             body=self.TEXT + f'\nYou join group {number}.') for number in numbers]
        agent.snapshot(self.before)
        self.board_read(*jobs)
        def read(row, *_arguments, **_options):
            return {'input_type': 'evidence', 'access_status': 'live', 'reader': 'Google Chrome (isolated)',
                    'read_at': '2026-12-28T10:00:00+00:00',
                    'job': dict(url=row['url'], title=row['title'], company='example', loc='', country='',
                                remote=True, body=self.page(row))}
        def review(source, *_):
            if source['job']['url'].endswith(failing):
                raise ValueError('Could not read the full posting; retained for browser review and retry.')
            return self.output(source)
        with mock.patch.object(browser_reader, 'ask_ahead'), \
                mock.patch.object(browser_reader, 'ask_shot', side_effect=lambda row: 'shot-' + row['url'][-1]) as asked, \
                mock.patch.object(agent.chrome_bridge, 'shot', side_effect=shot) as taken, \
                mock.patch.object(agent.time, 'sleep'), \
                mock.patch.object(agent, 'browser_source', side_effect=read), \
                mock.patch.dict(os.environ, {'JOBKIT_REVIEW_MODE': 'agent'}):
            result, _ = self.run_check(review, use_browser=True, **options)
        return result, asked, taken, jobs[1]['url']

    def test_a_page_with_no_job_text_is_closed_only_when_the_company_board_removed_the_job(self):
        import browser_reader
        import verify
        proof = {'current_board_read': True, 'target_absent': True, 'posting_removed': True, 'posting_status': 404}
        for closure, failed in ((None, 1), (proof, 0)):
            jobs = [self.posting(number, title=f'Senior QA Engineer, group {number}',
                                 body=self.TEXT + f'\nYou join group {number}.') for number in (1, 2)]
            agent.snapshot(self.before)
            self.board_read(*jobs)
            def read(row, *_arguments, **_options):
                return {'input_type': 'evidence', 'access_status': 'live', 'reader': 'Google Chrome (isolated)',
                        'read_at': '2026-12-28T10:00:00+00:00',
                        'job': dict(url=row['url'], title=row['title'], company='example', loc='', country='',
                                    remote=True, body=self.page(row))}
            def review(source, *_):
                if source['access_status'] == 'closed':
                    return self.output(source, 'closed')
                value = self.output(source)
                return dict(value, access_status='partial', bucket='check') if source['job']['url'].endswith('2') else value
            with mock.patch.object(browser_reader, 'ask_ahead'), mock.patch.object(browser_reader, 'ask_shot', return_value=None), \
                    mock.patch.object(verify, 'closure_evidence', return_value=closure and dict(closure)) as asked, \
                    mock.patch.object(agent, 'browser_source', side_effect=read), \
                    mock.patch.dict(os.environ, {'JOBKIT_REVIEW_MODE': 'agent'}):
                result, _ = self.run_check(review, use_browser=True, recheck=True)
            self.assertEqual(result['failed'], failed, closure)
            self.assertEqual([call.args[0]['url'][-1] for call in asked.call_args_list], ['2'])
            buckets = sorted(item['bucket'] for item in result['results'])
            self.assertEqual('closed' in buckets, bool(closure))

    def test_a_page_with_no_full_posting_goes_to_a_person_after_three_reads(self):
        import browser_reader
        import verify
        jobs = [self.posting(2, title='Senior QA Engineer, group 2', body=self.TEXT + '\nYou join group 2.')]
        agent.snapshot(self.before)
        self.board_read(*jobs)
        def read(row, *_arguments, **_options):
            return {'input_type': 'evidence', 'access_status': 'live', 'reader': 'Google Chrome (isolated)',
                    'read_at': '2026-12-28T10:00:00+00:00',
                    'job': dict(url=row['url'], title=row['title'], company='example', loc='', country='',
                                remote=True, body=self.page(row))}
        def review(source, *_):
            return dict(self.output(source), access_status='partial', bucket='check')
        outcomes = []
        for _ in range(agent.READ_TRIES):
            with mock.patch.object(browser_reader, 'ask_ahead'), mock.patch.object(browser_reader, 'ask_shot', return_value=None), \
                    mock.patch.object(verify, 'closure_evidence', return_value=None), \
                    mock.patch.object(agent, 'browser_source', side_effect=read), \
                    mock.patch.dict(os.environ, {'JOBKIT_REVIEW_MODE': 'agent'}):
                result, _ = self.run_check(review, use_browser=True)
            outcomes.append((result['reviewed'], result['failed'], result['pending']))
        self.assertEqual(outcomes, [(0, 1, 1), (0, 1, 1), (1, 0, 0)])
        self.assertEqual((result['results'][0]['bucket'], result['results'][0]['reason']), ('check', agent.NO_FULL_POSTING))
        self.assertLessEqual(len(agent.NO_FULL_POSTING.split()), 40)
        self.assertEqual(state.load(), {})
        agent.snapshot(self.before)
        self.board_read(*jobs)
        with mock.patch.object(agent, 'browser_source', side_effect=read), \
                mock.patch.dict(os.environ, {'JOBKIT_REVIEW_MODE': 'agent'}):
            again, call = self.run_check(review, use_browser=True)
        self.assertEqual((again['failed'], again['pending'], call.call_count), (0, 0, 0))

    def three_reads(self, read, review=None, runs=agent.READ_TRIES):
        """Run the review once per READ_TRIES with this page reader. Return each (reviewed, failed, pending)."""
        import browser_reader
        import verify
        outcomes = []
        for _ in range(runs):
            with mock.patch.object(browser_reader, 'ask_ahead'), mock.patch.object(browser_reader, 'ask_shot', return_value=None), \
                    mock.patch.object(verify, 'closure_evidence', return_value=None), \
                    mock.patch.object(agent, 'browser_source', side_effect=read), \
                    mock.patch.dict(os.environ, {'JOBKIT_REVIEW_MODE': 'agent'}):
                result, call = self.run_check(review, use_browser=True)
            outcomes.append((result['reviewed'], result['failed'], result['pending']))
        return outcomes, result, call

    def test_a_run_with_no_chrome_session_is_not_one_of_the_three_reads(self):
        import browser_reader
        jobs = [self.posting(2, title='Senior QA Engineer, group 2', body=self.TEXT + '\nYou join group 2.')]
        agent.snapshot(self.before)
        self.board_read(*jobs)
        def no_session(*_arguments, **_options):
            raise browser_reader.ReaderUnavailable(agent.chrome_bridge.QUICK_END + '; see chrome-pump.log')
        outcomes, _, call = self.three_reads(no_session)
        self.assertEqual((outcomes, call.call_count), ([(0, 1, 1)] * agent.READ_TRIES, 0))
        entry, = state.load().values()
        self.assertEqual((entry['browser_attempts'], entry.get('no_full_posting', 0)), (agent.READ_TRIES, 0))
        def read(row, *_arguments, **_options):
            return {'input_type': 'evidence', 'access_status': 'live', 'reader': 'Google Chrome (isolated)',
                    'read_at': '2026-12-28T10:00:00+00:00',
                    'job': dict(url=row['url'], title=row['title'], company='example', loc='', country='',
                                remote=True, body=self.page(row))}
        partial = lambda source, *_: dict(self.output(source), access_status='partial', bucket='check')
        outcomes, result, _ = self.three_reads(read, partial)
        self.assertEqual(outcomes, [(0, 1, 1), (0, 1, 1), (1, 0, 0)])
        self.assertEqual(result['results'][0]['reason'], agent.NO_FULL_POSTING)

    def test_a_page_that_the_reader_turns_down_goes_to_a_person_after_three_reads(self):
        import browser_reader
        jobs = [self.posting(2, title='Senior QA Engineer, group 2', body=self.TEXT + '\nYou join group 2.')]
        agent.snapshot(self.before)
        self.board_read(*jobs)
        def sign_in_page(row, *_arguments, **_options):
            raise browser_reader.IncompletePage(
                'Chrome did not expose a complete posting: Sign in; retained for retry',
                {'input_type': 'evidence', 'access_status': 'live', 'reader': 'Connected Chrome',
                 'read_at': '2026-12-28T10:00:00+00:00',
                 'job': dict(url=row['url'], title=row['title'], company='example', loc='', body='Sign in to continue.')})
        # One run reads the page twice, so the third read is the first one of the next run.
        outcomes, result, call = self.three_reads(sign_in_page, runs=2)
        self.assertEqual((outcomes, call.call_count), ([(0, 1, 1), (1, 0, 0)], 0))
        self.assertEqual((result['results'][0]['bucket'], result['results'][0]['reason']), ('check', agent.NO_FULL_POSTING))
        self.assertEqual(state.load(), {})

    def test_a_failed_review_keeps_a_screenshot_of_its_page_and_a_list_entry(self):
        answers = iter([None, {'url': 'asked', 'resolved_url': 'https://jobs.lever.co/example', 'page_title': 'All jobs',
                               'screenshot': 'QUJD', 'media_type': 'image/jpeg', 'taken_at': '2026-12-29T22:30:00-0300'}])
        result, asked, taken, url = self.failed_reviews(lambda key: next(answers))
        self.assertEqual((result['reviewed'], result['failed']), (1, 1))
        self.assertEqual([call.args[0]['url'] for call in asked.call_args_list], [url])
        self.assertEqual([call.args[0] for call in taken.call_args_list], ['shot-2', 'shot-2'])
        page = pathlib.Path(result['failure_list'])
        self.assertEqual(page, self.before.parent / 'failures.html')
        listed = json.loads((self.before.parent / 'failures.json').read_text())
        self.assertEqual(len(listed), 1)
        entry = listed[0]
        self.assertEqual((entry['url'], entry['status'], entry['screenshot_url'], entry['screenshot_at']),
                         (url, 'failed', 'https://jobs.lever.co/example', '2026-12-29T22:30:00-0300'))
        self.assertIn('Could not read the full posting', entry['reason'])
        self.assertEqual((self.before.parent / entry['screenshot']).read_bytes(), b'ABC')
        text = page.read_text()
        for part in (url, entry['screenshot'], 'Could not read the full posting', 'Failed reviews: 1'):
            self.assertIn(part, text)

    def test_a_failure_with_no_screenshot_is_listed_with_the_reason(self):
        result, asked, _, url = self.failed_reviews(lambda key: {'error': 'Chrome returned no result for this page'})
        entry = json.loads((self.before.parent / 'failures.json').read_text())[0]
        self.assertEqual((entry['url'], entry['screenshot'], entry['screenshot_note']),
                         (url, '', 'Chrome returned no result for this page'))
        self.assertIn('No screenshot. Chrome returned no result for this page', pathlib.Path(result['failure_list']).read_text())

    def test_a_screenshot_is_saved_during_the_step_and_two_jobs_on_one_page_share_it(self):
        import browser_reader
        folders = []
        def shot(key):
            folders.append(len(list(self.before.parent.glob('reviews/*/screenshot.json'))))
            return {'screenshot': 'QUJD', 'media_type': 'image/png'}
        with mock.patch.object(browser_reader, 'page_url', return_value='https://jobs.lever.co/example/list'):
            result, asked, _, _ = self.failed_reviews(shot, numbers=(1, 2, 3), failing=('1', '2'))
        self.assertEqual((result['reviewed'], result['failed'], asked.call_count), (1, 2, 1))
        self.assertEqual(folders, [0, 1])
        listed = json.loads((self.before.parent / 'failures.json').read_text())
        self.assertEqual(len(listed), 2)
        for entry in listed:
            self.assertEqual((self.before.parent / entry['screenshot']).read_bytes(), b'ABC')
            self.assertTrue(entry['screenshot'].endswith('screenshot.png'))
        self.assertEqual(len({entry['screenshot'] for entry in listed}), 2)

    def test_a_late_screenshot_does_not_hold_the_step(self):
        with mock.patch.object(agent.time, 'monotonic', side_effect=itertools.count(0, 100)):
            folder = self.root / 'late'
            folder.mkdir()
            with mock.patch.object(agent.chrome_bridge, 'shot', return_value=None), mock.patch.object(agent.time, 'sleep'):
                agent.save_shots({folder: 'key'})
        self.assertEqual(json.loads((folder / 'screenshot.json').read_text())['error'],
                         'Chrome did not take the screenshot in time')

    def test_a_run_with_a_page_limit_asks_for_no_screenshot_and_a_clean_run_writes_no_list(self):
        result, asked, _, url = self.failed_reviews(lambda key: None, browser_limit=5)
        self.assertEqual((result['failed'], asked.call_count), (1, 0))
        self.assertIn('Chrome was not asked for one', pathlib.Path(result['failure_list']).read_text())
        import failure_list
        empty = self.root / 'clean-step'
        (empty / 'reviews').mkdir(parents=True)
        self.assertIsNone(failure_list.write(empty))
        self.assertFalse((empty / 'failures.html').exists())

    def test_chrome_gets_the_next_page_while_the_job_in_hand_is_reviewed(self):
        import browser_reader
        open_jobs = [self.posting(number, title=f'Senior QA Engineer, group {number}',
                                  body=self.TEXT + f'\nYou join group {number}.') for number in (1, 2, 3)]
        excluded = self.posting(4, title='Hardware Test Technician, team 4', loc='United States', body=self.GERMANY)
        disputed = self.posting(5, title='Hardware Test Engineer, team 5', loc='United States',
                                body=self.TEXT + '\nYou join team 5.')
        agent.snapshot(self.before)
        self.board_read(*open_jobs, excluded, disputed)
        events = []
        def read(row, *_arguments, **_options):
            events.append(('read', row['url'][-1]))
            return {'input_type': 'evidence', 'access_status': 'live', 'reader': 'Google Chrome (isolated)',
                    'read_at': '2026-12-28T10:00:00+00:00',
                    'job': dict(url=row['url'], title=row['title'], company='example', loc='', country='',
                                remote=True, body=self.page(row))}
        with mock.patch.object(browser_reader, 'ask_ahead',
                               side_effect=lambda row: events.append(('ask', row['url'][-1]))), \
                mock.patch.object(agent, 'browser_source', side_effect=read), \
                mock.patch.dict(os.environ, {'JOBKIT_REVIEW_MODE': 'agent'}):
            result, call = self.run_check(self.by_place, use_browser=True)
        self.assertEqual((result['reviewed'], result['no_page_read']), (5, 1))
        place = {event: events.index(event) for event in events}
        for number in '123':
            self.assertLess(place[('ask', number)], place[('read', number)])
        self.assertLess(place[('ask', '2')], place[('read', '1')])
        self.assertLess(place[('ask', '3')], place[('read', '2')])
        self.assertLess(place[('ask', '1')], place[('ask', '2')])
        self.assertNotIn(('ask', '4'), events)
        self.assertLess(place[('ask', '5')], place[('read', '5')])
        events.clear()
        agent.snapshot(self.before)
        self.board_read(*[dict(job, body=job['body'] + '\nNew team lead.') for job in open_jobs])
        with mock.patch.object(browser_reader, 'ask_ahead',
                               side_effect=lambda row: events.append(('ask', row['url'][-1]))), \
                mock.patch.object(agent, 'browser_source', side_effect=read), \
                mock.patch.dict(os.environ, {'JOBKIT_REVIEW_MODE': 'agent'}):
            self.run_check(self.by_place, use_browser=True, browser_limit=2)
        self.assertEqual([event for event in events if event[0] == 'ask'], [])

    def test_a_usage_limit_in_a_review_in_flight_pauses_the_run(self):
        self.excluded_jobs(3)
        def classify(*_):
            raise agent.ClassifierLimit('usage limit')
        result, call, page = self.run_with_chrome(classify)
        self.assertEqual((result['reviewed'], result['pending'], page.call_count), (0, 3, 0))
        self.assertTrue(result['step_failed'])
        self.assertEqual({item['status'] for item in state.load().values()}, {'paused'})

    def test_the_page_is_read_when_the_saved_text_does_not_confirm_the_exclusion(self):
        self.excluded_by_the_rules()
        read = []
        def classify(source, *_):
            read.append(source.get('reader', agent.SAVED_TEXT))
            return self.output(source, 'clean')
        result, call, page = self.run_with_chrome(classify)
        self.assertEqual((read, page.call_count), ([agent.SAVED_TEXT, 'Google Chrome (isolated)'], 1))
        self.assertEqual((result['reviewed'], result['shortlisted'], result['no_page_read']), (1, 1, 0))
        review = review_decisions.load()[self.url]
        self.assertEqual((review['bucket'], review['reader'], review['location_page_checked']),
                         ('clean', 'Google Chrome (isolated)', True))

    def test_the_page_is_read_when_the_review_of_the_saved_text_fails(self):
        self.excluded_by_the_rules()
        def classify(source, *_):
            if 'reader' not in source:
                raise ValueError('Posting review failed after retry: no result')
            return self.output(source, 'country')
        result, call, page = self.run_with_chrome(classify)
        self.assertEqual((call.call_count, page.call_count, result['archived'], result['no_page_read']), (2, 1, 1, 0))

    def test_a_job_with_no_exclusion_is_reviewed_from_the_page_only(self):
        agent.snapshot(self.before)
        self.board_read(self.posting())
        self.assertFalse(self.row()['hard'])
        result, call, page = self.run_with_chrome(self.by_place)
        self.assertEqual((call.call_count, page.call_count, result['no_page_read']), (1, 1, 0))
        self.assertTrue(review_decisions.load()[self.url]['location_page_checked'])

    def test_a_saved_exclusion_stands_when_the_rules_exclude_the_new_text_too(self):
        job = self.excluded_by_the_rules()
        self.run_with_chrome(self.by_place)
        agent.snapshot(self.before)
        self.board_read(dict(job, body=self.TEXT + ' This role hires in Germany only. Applicants need a German address.'))
        self.assertTrue(self.row()['hard'])
        result, call, page = self.run_with_chrome(self.by_place)
        self.assertEqual((call.call_count, page.call_count, result['pending']), (0, 0, 0))
        self.assertEqual(self.row()['bucket'], 'luna_filtered')

    def test_a_saved_exclusion_the_rules_do_not_repeat_is_judged_again_from_the_saved_text(self):
        job = self.excluded_by_the_rules()
        self.run_with_chrome(self.by_place)
        agent.snapshot(self.before)
        self.board_read(dict(job, loc='Remote LATAM',
                             body=self.TEXT + ' This role hires in Germany only. Applicants need a German address.'))
        self.assertFalse(agent.script_verdict(self.row(), bodies.load())['hard'])
        result, call, page = self.run_with_chrome(self.by_place)
        self.assertEqual((call.call_count, page.call_count, result['no_page_read']), (1, 0, 1))

    def test_only_the_page_can_exclude_a_job_for_its_place_or_office(self):
        job = self.excluded_by_the_rules()
        self.run_with_chrome(self.by_place)
        agent.snapshot(self.before)
        self.board_read(dict(job, loc='Remote LATAM',
                             body=self.TEXT + ' This role hires in Germany only. Applicants need a German address.'))
        for bucket in ('country', 'onsite'):
            def exclude(source, *_):
                value = self.output(source, 'country')
                return value if bucket == 'country' else dict(value, bucket=bucket, location_eligible='yes', arrangement='onsite')
            result, call, page = self.run_with_chrome(exclude, urls=[self.url], recheck=True)
            self.assertEqual((call.call_count, page.call_count, result['no_page_read']), (2, 1, 0))

    def test_the_review_step_fails_when_failed_reviews_outnumber_finished_ones(self):
        jobs = [self.posting(number, title=f'QA Engineer {number}') for number in range(1, 6)]
        def broken_after(finished):
            done = []
            def classify(source, *_):
                if len(done) >= finished:
                    raise ValueError('Posting review failed after retry: CLI exit 1')
                done.append(source['job']['url'])
                return self.output(source)
            return classify
        agent.snapshot(self.before)
        self.board_read(*jobs)
        result, _, _ = self.run_with_page(self.page, broken_after(1))
        self.assertEqual((result['reviewed'], result['failed'], result['step_failed']), (1, 4, True))
        # The failed jobs stay queued. A run with more finished reviews than failures is not a failed step.
        result, _, _ = self.run_with_page(self.page, broken_after(2))
        self.assertEqual((result['reviewed'], result['failed'], result['step_failed'], result['pending']), (2, 2, False, 2))
        result, _, _ = self.run_with_page(self.page, broken_after(2))
        self.assertEqual((result['reviewed'], result['failed'], result['pending']), (2, 0, 0))

    def test_a_week_of_daily_runs_reviews_each_posting_once_and_keeps_your_marks(self):
        """The whole flow: found, reviewed, shown, marked, read again by the board, put up again."""
        keep = self.posting(1)
        excluded = self.posting(2, title='Lead QA Engineer', loc='Remote Germany', body=self.GERMANY)
        long = self.TEXT + ' ' + ' '.join(f'word{i}' for i in range(60))
        passed = self.posting(3, title='QA Manager', body=long)
        applied = self.posting(4, title='Staff QA Engineer', body=long)
        jobs = [keep, excluded, passed, applied]
        calls = []
        def shown():
            return sorted(r['url'][-1] for r in report.load() if r['bucket'] in ('clean', 'check', 'level'))

        result, call, _ = self.daily_run(*jobs)
        calls.append(call.call_count)
        self.assertEqual(shown(), ['1', '3', '4'])
        marks.set_fields(passed['url'], state='wont', note='Not for me')
        marks.set_fields(applied['url'], state='applied')
        self.assertEqual(shown(), ['1'])

        for day in range(2, 8):
            if day == 4:
                # Three jobs are put up again under new links with the same text.
                jobs += [self.posting(5, title='Lead QA Engineer', loc='Remote Germany', body=self.GERMANY),
                         self.posting(6, title='QA Manager', body=long),
                         self.posting(7, title='Staff QA Engineer', body=long)]
            if day == 6:
                jobs[0] = dict(keep, body=keep['body'] + ' New: on-call duty one week each month.')
            result, call, _ = self.daily_run(*jobs)
            calls.append(call.call_count)
            with self.subTest(day=day):
                self.assertEqual(result['pending'], 0)
                self.assertEqual(shown(), ['1'])
        # Day 1 reviews the four jobs. Day 6 reviews the one edited job. No other day starts a review.
        self.assertEqual(calls, [4, 0, 0, 0, 0, 1, 0])
        rows = {r['url'][-1]: r for r in report.load()}
        self.assertEqual({n: rows[n]['bucket'] for n in '234567'},
                         {'2': 'luna_filtered', '5': 'luna_filtered', '3': 'handled', '6': 'handled',
                          '4': 'handled', '7': 'handled'})
        self.assertEqual((rows['6']['state'], rows['7']['state']), ('wont', 'applied'))
        self.assertEqual(marks.load()[passed['url']]['note'], 'Not for me')
        self.assertEqual(state.load(), {})

    def test_confirmed_exclusion_goes_to_luna_filtered_not_manual_wont(self):
        self.add(loc='Remote Germany')
        marks.set_fields(self.url, verdict='good', note='My personal note')
        result, _ = self.run_check(lambda source, *_: self.output(source, 'country'))
        self.assertEqual(result['archived'], 1)
        self.assertEqual(report.load()[0]['bucket'], 'luna_filtered')
        saved = marks.load()[self.url]
        self.assertEqual(saved['state'], 'luna_filtered')
        self.assertEqual(saved['verdict'], 'good')
        self.assertTrue(saved['note'].startswith('My personal note\n'))

    def test_changed_content_reopens_only_automatic_archive(self):
        self.add(loc='Remote Germany')
        self.run_check(lambda source, *_: self.output(source, 'country'))
        agent.snapshot(self.before)
        self.add(loc='Remote LATAM', body='New description: build software tests. Remote LATAM.')
        result, call = self.run_check()
        self.assertEqual(call.call_count, 1)
        self.assertEqual(result['shortlisted'], 1)
        self.assertEqual(result['recovered'], 1)
        self.assertEqual(marks.load()[self.url]['state'], '')
        self.assertEqual(report.load()[0]['bucket'], 'clean')

    def test_manual_states_and_an_applied_role_on_another_url_are_preserved(self):
        ad = 'Test the payments platform. ' + ' '.join(f'word{i}' for i in range(60))
        self.add(body=ad)
        marks.set_fields(self.url, state='applied', note='Submitted')
        agent.snapshot(self.before)
        another = self.url[:-1] + '2'
        self.add(another, body=ad)
        untouched = marks.F.read_bytes()
        _, call = self.run_check()
        call.assert_not_called()
        self.assertEqual(marks.F.read_bytes(), untouched)
        self.assertTrue(all(r['state'] == 'applied' for r in report.load()))
        self.add(self.url[:-1] + '3', title='QA Manager')
        marks.set_fields(self.url[:-1] + '3', state='wont', note='My decision')
        untouched = marks.F.read_bytes()
        _, call = self.run_check()
        call.assert_not_called()
        self.assertEqual(marks.F.read_bytes(), untouched)

    def test_user_application_during_call_is_preserved(self):
        self.add()
        def applied(source, *_):
            marks.set_fields(self.url, state='applied', note='Just applied')
            return self.output(source)
        result, _ = self.run_check(applied)
        self.assertEqual(result['manual_or_missing'], 1)
        self.assertEqual(marks.load()[self.url]['note'], 'Just applied')
        self.assertFalse(review_decisions.F.exists())
        self.assertEqual(report.load()[0]['bucket'], 'handled')

    def test_failed_call_preserves_archive_and_retries_without_new_content(self):
        self.add(loc='Germany')
        marks.set_fields(self.url, state='luna_filtered', note='Old exclusion')
        result, _ = self.run_check(lambda *_: (_ for _ in ()).throw(ValueError('CLI unavailable')))
        self.assertEqual(result['failed'], 1)
        self.assertEqual(report.load()[0]['bucket'], 'luna_filtered')
        self.assertTrue(report.load()[0]['agent_pending'])
        self.assertEqual(marks.load()[self.url]['state'], 'luna_filtered')
        self.assertEqual(runlog.last('agent_check', ok_only=False)['pending'], 1)
        agent.snapshot(self.before)
        result, call = self.run_check()
        self.assertEqual(call.call_count, 1)
        self.assertEqual(result['pending'], 0)
        self.assertEqual(report.load()[0]['bucket'], 'clean')

    def test_unread_or_unconfirmed_closure_is_not_archived(self):
        self.add(cache=False, closed='2026-10-08')
        unread = dict(input_type='url', access_status='unread', job=dict(url=self.url, title='', body=''))
        with mock.patch.object(self.shared, 'prepare_url', return_value=unread), \
                mock.patch.object(agent, 'shared_classifier', return_value=self.shared):
            result, _ = self.run_check()
        self.assertEqual(result['pending'], 1)
        self.assertEqual(state.load()[state.identity(self.url)]['status'], 'needs_browser')
        self.assertEqual(report.load()[0]['bucket'], 'closed')
        self.assertEqual(marks.load(), {})

    def test_verified_closure_is_routed_after_fresh_corroboration(self):
        self.add(cache=False, closed='2026-10-08')
        closed = dict(input_type='url', access_status='closed',
                      job=dict(url=self.url, title='Senior QA Engineer', body=''),
                      closure_evidence={'current_board_read': True, 'target_absent': True})
        with mock.patch.object(self.shared, 'prepare_url', return_value=closed), \
                mock.patch.object(agent, 'shared_classifier', return_value=self.shared):
            result, _ = self.run_check(lambda source, *_: self.output(source, 'closed'))
        self.assertEqual(result['archived'], 1)
        self.assertEqual(report.load()[0]['bucket'], 'luna_filtered')
        self.assertIn('Closed', marks.load()[self.url]['note'])

    def test_posting_changed_during_call_cannot_receive_stale_decision(self):
        self.add()
        def changed(source, *_):
            self.add(loc='Remote Germany', body='Changed to Germany-only software QA.',
                     hard=['location: Germany'])
            return self.output(source)
        result, _ = self.run_check(changed)
        self.assertEqual(result['pending'], 1)
        self.assertIn('changed during', state.load()[state.identity(self.url)]['reason'])
        self.assertFalse(review_decisions.F.exists())
        self.assertEqual(report.load()[0]['bucket'], 'country')

    def test_pending_exclusions_stay_put_until_luna_saves_a_decision(self):
        for index, (bucket, hard) in enumerate((
                ('country', ['location: United States']),
                ('blocked', ['US citizenship required']))):
            with self.subTest(bucket=bucket):
                url = self.url[:-1] + str(index + 2)
                self.add(url, hard=hard)
                def classify(source, *_):
                    row = next(r for r in report.load() if r['url'] == url)
                    self.assertEqual(row['bucket'], bucket)
                    self.assertEqual(row['hard'], hard)
                    self.assertTrue(row['agent_pending'])
                    self.assertIn('Agent check pending:', ' '.join(row['soft']))
                    return self.output(source, 'clean')
                self.run_check(classify)
                row = next(r for r in report.load() if r['url'] == url)
                self.assertEqual(row['bucket'], 'clean')
                self.assertFalse(row.get('agent_pending'))

    def test_review_remains_pending_if_saving_the_decision_fails(self):
        self.add(hard=['location: United States'])
        with mock.patch.object(agent, 'persist', side_effect=OSError('write failed')):
            result, _ = self.run_check()
        self.assertEqual(result['pending'], 1)
        self.assertEqual(report.load()[0]['bucket'], 'country')
        self.assertTrue(report.load()[0]['agent_pending'])

    def test_greenhouse_aliases_are_reviewed_once_and_routed_together(self):
        old = 'https://boards.greenhouse.io/example/jobs/12345'
        new = 'https://job-boards.greenhouse.io/example/jobs/12345'
        self.add(old, loc='Remote Germany')
        self.add(new, loc='Remote Germany')
        result, call = self.run_check(lambda source, *_: self.output(source, 'country'))
        self.assertEqual(call.call_count, 1)
        self.assertEqual(result['reviewed'], 1)
        self.assertTrue(all(r['bucket'] == 'luna_filtered' for r in report.load()))

    def test_a_closed_job_with_two_spellings_of_its_link_is_closed_once_and_none_fails(self):
        link = 'https://jobs.smartrecruiters.com/Example/744000162335140-qa-engineer'
        self.add(link)
        self.add(link + '%23')
        def gone(row, *_arguments, **_options):
            return dict(input_type='url', access_status='closed', job=dict(url=row['url'], title='Senior QA Engineer', body=''),
                        closure_evidence={'current_board_read': True, 'target_absent': True})
        with mock.patch.object(agent, 'prepare_source', side_effect=gone):
            result, call = self.run_check(lambda source, *_: self.output(source, 'closed'))
        self.assertEqual((call.call_count, result['reviewed'], result['cached'], result['failed'], result['pending']), (1, 1, 1, 0, 0))
        self.assertEqual({r['bucket'] for r in report.load()}, {'luna_filtered'})

    def test_a_spelling_that_was_covered_does_not_stop_the_jobs_near_it(self):
        link = 'https://jobs.smartrecruiters.com/Example/744000162335140-accountant'
        others = [f'https://jobs.smartrecruiters.com/Example/7440001623352{n:02}-accountant' for n in range(8)]
        for url in (link, *others, link + '?utm_source=x'):
            self.add(url, title='Accountant')
        with mock.patch.object(agent, 'share_with_waiting', side_effect=lambda first, waiting, share=4: [link, *others, link + '?utm_source=x']), \
                mock.patch.object(agent, 'fill_page_gaps', side_effect=lambda targets, no_page, share=4: targets), \
                mock.patch.dict(os.environ, {'JOBKIT_REVIEW_MODE': 'agent'}):
            result, call = self.run_check(lambda source, *_: self.output(source, 'notqa'), use_browser=True, browser_limit=50)
        self.assertEqual((call.call_count, result['reviewed'], result['cached'], result['failed'], result['pending']), (9, 9, 1, 0, 0))

    def test_a_spelling_that_failed_first_leaves_no_failure_when_the_other_is_reviewed(self):
        link = 'https://jobs.smartrecruiters.com/Example/744000162335140-qa-engineer'
        for url in (link, link + '%23'):
            self.add(url)
        tried = []
        def once(source, *_):
            tried.append(source['job']['url'])
            if len(tried) == 1:
                raise ValueError('no answer')
            return self.output(source)
        result, _ = self.run_check(once)
        self.assertEqual((result['reviewed'], result['failed'], result['pending']), (1, 0, 0))
        self.assertFalse(list(self.root.glob('run/reviews/*/failure.json')))

    def test_two_spellings_of_a_linkedin_job_are_covered_by_one_review(self):
        link = 'https://jobs.smartrecruiters.com/Example/744000162335140-qa-engineer'
        report.GOOGLE.write_text(json.dumps([
            dict(url=url, company='example', title='Senior QA Engineer', hard=[], soft=[], bucket='check', loc='Remote LATAM',
                 first_seen='2026-10-08', posted='', pay='', source_section='linkedin_jobs') for url in (link, link + '%23')]))
        def gone(row, *_arguments, **_options):
            return dict(input_type='url', access_status='closed', job=dict(url=row['url'], title='Senior QA Engineer', body=''),
                        closure_evidence={'current_board_read': True, 'target_absent': True})
        with mock.patch.object(agent, 'prepare_source', side_effect=gone):
            result, _ = self.run_check(lambda source, *_: self.output(source, 'closed'))
        self.assertEqual((result['reviewed'], result['cached'], result['failed'], result['pending']), (1, 1, 0, 0))

    def test_a_failure_of_an_earlier_run_is_not_taken_from_this_count(self):
        link = 'https://jobs.smartrecruiters.com/Example/744000162335140-qa-engineer'
        for url in (link, link + '%23'):
            self.add(url)
        def no_answer(*_):
            raise ValueError('no answer')
        self.assertEqual(self.run_check(no_answer)[0]['failed'], 2)
        result, _ = self.run_check(lambda source, *_: self.output(source))
        self.assertEqual((result['reviewed'], result['failed'], result['pending']), (1, 0, 0))

    def test_a_link_you_marked_keeps_your_mark_when_its_other_spelling_is_reviewed(self):
        link = 'https://jobs.smartrecruiters.com/Example/744000162335140-qa-engineer'
        self.add(link)
        self.add(link + '%23')
        marks.set_fields(link, state='wont')
        self.run_check(lambda source, *_: self.output(source, 'country'))
        self.assertEqual(marks.load()[link]['state'], 'wont')

    def test_skill_changes_expire_automated_reviews_without_a_content_change(self):
        job = self.add()
        self.run_check()
        stored = review_decisions.load()
        stored[review_decisions.identity(self.url)]['luna_review_version'] = 'shared-job-classify:old'
        review_decisions.F.write_text(json.dumps(stored))
        agent.snapshot(self.before)
        _, call = self.run_check()
        self.assertEqual(call.call_count, 1)
        self.assertEqual(review_decisions.match(job)['luna_review_version'], agent.signature())

    def test_corrupt_retry_queue_cannot_be_silently_overwritten(self):
        state.F.write_text('broken JSON')
        with self.assertRaises(ValueError):
            agent.run(self.before)
        self.assertEqual(state.F.read_text(), 'broken JSON')

    def test_archived_display_label_is_not_counted_as_a_script_correction(self):
        self.add(loc='Remote Germany')
        self.run_check(lambda source, *_: self.output(source, 'country'))
        stored = review_decisions.load()
        stored[state.identity(self.url)]['luna_review_version'] = 'one-shot-v4'
        review_decisions.F.write_text(json.dumps(stored))
        result, call = self.run_check(lambda source, *_: self.output(source, 'country'))
        self.assertEqual(call.call_count, 1)
        self.assertEqual(result['confirmed'], 1)
        self.assertEqual(result['corrected'], 0)

    def test_today_replay_does_not_review_older_history(self):
        self.add()
        older = self.url[:-1] + '2'
        self.add(older, title='Older QA Engineer')
        board = json.loads(self.board.read_text())
        board[older]['date'] = '2026-09-01'
        self.board.write_text(json.dumps(board))
        with mock.patch.object(agent, 'datetime') as clock:
            clock.now.return_value.date.return_value.isoformat.return_value = '2026-10-08'
            agent.today_snapshot(self.before)
        result, call = self.run_check()
        self.assertEqual(call.call_count, 1)
        self.assertEqual(result['reviewed'], 1)
        self.assertNotIn(state.identity(older), review_decisions.load())


if __name__ == '__main__':
    unittest.main()
