"""The daily confirmation uses new source content and never hides failures."""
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
           "ROLE_NOUN": "software QA", "TARGET_LABEL": "senior", "HOME_LABEL": "Brazil",
           "REVIEW_ACCEPTED_LOC": r"Portugal|Spain|Madrid|Barcelona|Lisbon|Porto"}
(_me / "search.py").write_text("".join(f"{k} = {v!r}\n" for k, v in _values.items()), encoding="utf-8")
scan_fixture.bind(_me)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import scan_agent as agent
import scan_agent_state as state
import bodies
import gmail_check
import judge
import marks
import notify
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
            (gmail_check, 'STATE', self.root / 'gmail.json'),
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
        checks = gmail_check.load()
        checks[url] = dict(match='none', checked_at=runlog.now())
        gmail_check.STATE.write_text(json.dumps({'checks': checks}))
        if cache:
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
        if bucket == 'closed':
            decision.update(location_eligible='unclear', software_qa='unclear', arrangement='unclear')
        if source['access_status'] == 'unread':
            decision.update(bucket='check', location_eligible='unclear', software_qa='unclear',
                            arrangement='unclear', evidence_ids=[])
        self.shared.validate(decision, source)
        return {**decision, 'category': agent_review.LABELS[decision['bucket']],
                'evidence': self.shared.resolve_evidence(decision, source), 'model': agent.MODEL,
                'effort': 'high', 'seconds': 1.0, 'usage': {'input_tokens': 100, 'output_tokens': 20}}

    def run_check(self, classifier=None):
        with mock.patch.object(agent, 'classify', side_effect=classifier or (lambda source, *_: self.output(source))) as call, \
                contextlib.redirect_stdout(io.StringIO()):
            result = agent.run(self.before)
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
        agent.snapshot(self.before)
        result, call = self.run_check()
        call.assert_not_called()
        self.assertEqual(result['pending'], 0)
        self.assertFalse(marks.F.exists())
        self.assertFalse(review_decisions.F.exists())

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

    def run_with_page(self, text, classifier=None):
        """A review that reads the posting page, as the Chrome reader does, and not the scan text."""
        def read(row, *_arguments, **_options):
            return {'input_type': 'evidence', 'access_status': 'live', 'reader': 'Google Chrome (isolated)',
                    'job': dict(url=row['url'], title=row['title'], company='example', loc=row.get('loc', ''),
                                country='', remote=True, body=text)}
        with mock.patch.object(agent, 'prepare_source', side_effect=read) as reader:
            result, call = self.run_check(classifier)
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
        self.add()
        marks.set_fields(self.url, state='applied', note='Submitted')
        agent.snapshot(self.before)
        another = self.url[:-1] + '2'
        self.add(another)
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
        self.assertTrue(any('posting review' in reason for reason in notify.failures()))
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
