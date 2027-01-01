"""A single posting review routes and persists decisions safely."""
import atexit
import os
import pathlib
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import scan_fixture

_root = tempfile.TemporaryDirectory(prefix="jobkit-tests-")
atexit.register(_root.cleanup)
_me = pathlib.Path(_root.name) / "me"
_me.mkdir()
(_me / "search.py").write_text(
    'NAME = ""\n'
    'TIMEZONE = "UTC"\n'
    'PORT = 8777\n'
    'ROLE_NOUN = "software QA"\n'
    'TARGET_LABEL = "senior"\n'
    'HOME_LABEL = "Brazil"\n'
    'ROLE_GATE = r"\\bqa\\b|quality|test"\n'
    'TARGET_TITLE = r"senior|lead|staff|principal|sênior"\n'
    'EXCLUDE_TITLES = r"manager"\n'
    'LOWER_LEVEL = r"\\bjunior\\b|mid[- ]level"\n'
    'HOME_PLACES = r"Brazil|LATAM|Latin America|Portugal|Spain|Europe"\n'
    'HOME_COUNTRY_CODES = ["BR", "PT", "ES"]\n'
    'GOOGLE_QUERIES = []\n'
    'REVIEW_ACCEPTED_LOC = r"Portugal|Spain|Madrid|Barcelona|Lisbon|Porto"\n',
    encoding="utf-8")
scan_fixture.bind(_me)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import contextlib
import io
import json
import pathlib
import tempfile
import unittest
from unittest import mock

import bodies
import scan_review as luna
import marks
import report
import review_decisions
import rule_reports


class OneShotTests(unittest.TestCase):
    def setUp(self):
        scan_fixture.bind(_me)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        self.url = 'https://jobs.lever.co/example/00000000-0000-0000-0000-000000000001'
        self.job = dict(url=self.url, title='QA Engineer', loc='Remote Europe', country='',
                        remote=True, company='example', body='Build automated software tests.')
        self.row = dict(url=self.url, title='QA Engineer', company='example')
        self.audit = self.root/'audit'; self.audit.mkdir()
        self.board = self.root/'board.json'; self.google = self.root/'google.json'
        self.board.write_text(json.dumps({self.url:dict(company='example', title='QA Engineer',
            blocked=[], check=['title is not a staff-level quality role'], date='2026-10-07')}))
        self.google.write_text('[]')
        for obj, attr, value in ((report,'BOARD',self.board), (report,'GOOGLE',self.google),
            (marks,'F',self.root/'marks.json'), (bodies,'F',self.root/'bodies.gz'),
            (review_decisions,'F',self.root/'reviews.json'), (rule_reports,'F',self.root/'reports.json')):
            patch = mock.patch.object(obj,attr,value); patch.start(); self.addCleanup(patch.stop)
        patch = mock.patch.object(report,'main'); patch.start(); self.addCleanup(patch.stop)
        patch = mock.patch.object(report.scan_agent_state, 'load', return_value={})
        patch.start(); self.addCleanup(patch.stop)

    def decision(self,bucket='level'):
        return dict(bucket=bucket, location_eligible='yes', software_qa='yes', arrangement='remote',
            legal_restriction=False, reason='Remote Europe software testing role below senior level.',
            evidence_ids=['e001'], evidence=['QA Engineer'], model=luna.MODEL, reasoning_effort='low')

    def test_the_command_for_one_job_prints_and_saves_its_result(self):
        evidence = self.root/'evidence.json'
        evidence.write_text(json.dumps(self.job))
        printed = io.StringIO()
        with mock.patch.object(luna, 'classify', return_value=self.decision()), \
                mock.patch.object(luna.config, 'STATE', self.root), contextlib.redirect_stdout(printed):
            self.assertEqual(luna.main([self.url, '--evidence', str(evidence)]), 0)
        result = json.loads(printed.getvalue())
        self.assertEqual((result['status'], result['url']), ('routed', self.url))
        self.assertEqual(json.loads((pathlib.Path(result['audit'])/'result.json').read_text()), result)

    def test_promotion_reopens_only_automatic_archive_and_survives_judging(self):
        marks.set_fields(self.url,state='luna_filtered',note='Human note\nLuna review (old): old finding')
        result=luna.persist(self.url,self.row,self.job,self.decision(),self.audit)
        self.assertEqual(result['destination'],'One level down')
        self.assertEqual(marks.load()[self.url]['state'],'')
        self.assertTrue(marks.load()[self.url]['note'].startswith('Human note\n'))
        self.assertEqual(report.load()[0]['bucket'],'level')
        self.assertEqual(review_decisions.match(self.job)['bucket'],'level')

    def test_uncertain_fit_is_kept_in_check_instead_of_archived(self):
        decision={**self.decision('check'),'location_eligible':'unclear','reason':'Confirm Portugal hiring.'}
        luna.persist(self.url,self.row,self.job,decision,self.audit)
        self.assertEqual(report.load()[0]['bucket'],'check')
        self.assertFalse(marks.is_handled(marks.load()[self.url]))

    def test_exclusion_is_archived_without_manual_rejection(self):
        decision={**self.decision('country'),'location_eligible':'no','reason':'US-only hiring.'}
        luna.persist(self.url,self.row,self.job,decision,self.audit)
        self.assertEqual(report.load()[0]['bucket'],'luna_filtered')
        self.assertEqual(marks.load()[self.url]['state'],'luna_filtered')

    def test_applied_mark_is_preserved_before_fetching(self):
        marks.set_fields(self.url,state='applied',note='Submitted directly')
        original=marks.load()
        with mock.patch.object(luna.reported_check,'read') as read:
            result=luna.review(self.url)
        self.assertEqual(result['status'],'manual_mark_preserved')
        self.assertEqual(marks.load(),original)
        read.assert_not_called()

    def test_access_failure_does_not_mutate_or_classify(self):
        before=self.board.read_text()
        with mock.patch.object(luna.reported_check,'read',return_value=('unknown',None)), \
             mock.patch.object(luna,'classify') as classify:
            result=luna.review(self.url)
        self.assertEqual(result['status'],'needs_browser')
        self.assertFalse(result['changed'])
        self.assertEqual(self.board.read_text(),before)
        self.assertEqual(marks.load(),{})
        classify.assert_not_called()

    def test_excerpts_are_exact_and_unknown_references_fail(self):
        source=luna.excerpts({**self.job,'body':'<p>'+('Exact words. '*60)+'</p>'})
        hay=' '.join(luna.normal(self.job.get(field)) for field in ('title','loc','country'))+' '+luna.normal('Exact words. '*60)
        self.assertTrue(all(s['text'] in hay and len(s['text'])<=180 for s in source.values()))
        with self.assertRaises(ValueError):
            luna.validate({**self.decision(),'evidence_ids':['invented']},source,'live')

    def test_clean_cannot_hide_unresolved_eligibility(self):
        with self.assertRaises(ValueError):
            luna.validate({**self.decision('clean'),'location_eligible':'unclear'},luna.excerpts(self.job),'live')

    def test_madrid_is_not_wrong_country_because_remote_scope_is_unclear(self):
        job={**self.job,'loc':'Berlin, Germany; Madrid, Spain','remote':None,
             'body':'Flexible work location. Work from home or from the office.'}
        patch=mock.patch.object(luna,'ACCEPTED_LOC',luna.re.compile('Madrid|Lisbon',luna.re.I)); patch.start(); self.addCleanup(patch.stop)
        with self.assertRaises(ValueError):
            luna.validate({**self.decision('country'),'location_eligible':'no'},luna.excerpts(job),'live')

    def test_explicit_residency_restriction_can_still_exclude_a_spain_office(self):
        job={**self.job,'loc':'Madrid, Spain','body':'Applicants must be based in the United States.'}
        decision={**self.decision('country'),'location_eligible':'no'}
        self.assertEqual(luna.validate(decision,luna.excerpts(job),'live')['bucket'],'country')

    def test_resolved_report_no_longer_overrides_a_positive_review(self):
        self.root.joinpath('reports.json').write_text(json.dumps([dict(url=self.url,open=True,note='Wrong country')]))
        luna.persist(self.url,self.row,self.job,self.decision('clean'),self.audit)
        self.assertEqual(report.load()[0]['bucket'],'clean')
        self.assertFalse(rule_reports.load()[0]['open'])

    def test_running_scanner_cannot_restore_old_derived_classification(self):
        luna.persist(self.url,self.row,self.job,self.decision('check'),self.audit)
        board=json.loads(self.board.read_text())
        board[self.url]['check']=['title is not a staff-level quality role']
        self.board.write_text(json.dumps(board))
        self.assertEqual(report.load()[0]['bucket'],'check')

    def scan_saves(self, **changes):
        cache = bodies.load()
        bodies.put(cache, self.url, {**self.job, **changes})
        bodies.save(cache)

    def test_a_review_of_the_page_text_keeps_its_result_when_the_scan_saves_its_own_text(self):
        self.scan_saves()
        page = {**self.job, 'body': 'Back to jobs QA Engineer Apply Build automated software tests. Submit application'}
        luna.persist(self.url, self.row, page, self.decision('clean'), self.audit)
        saved = review_decisions.load()[self.url]
        self.assertEqual(saved['fingerprint'], review_decisions.fingerprint(page))
        self.assertEqual(saved['scan_fingerprints'], [review_decisions.fingerprint(self.job)])
        self.assertEqual(report.load()[0]['bucket'], 'clean')
        self.scan_saves()
        row = report.load()[0]
        self.assertEqual(row['bucket'], 'clean')
        self.assertNotIn('refresh', ' '.join(row['soft']))
        self.scan_saves(body='Now requires office attendance in another country.')
        row = report.load()[0]
        self.assertEqual(row['bucket'], 'check')
        self.assertIn('refresh Agent review', ' '.join(row['soft']))

    def test_a_review_keeps_the_title_and_location_the_scan_saved_and_fills_an_empty_one(self):
        board = json.loads(self.board.read_text())
        board[self.url].update(title='QA Engineer', loc='Remote Europe')
        self.board.write_text(json.dumps(board))
        self.google.write_text(json.dumps([dict(url=self.url, company='example', title='', loc='', hard=[], soft=[],
                                                bucket='check', first_seen='2026-10-07')]))
        self.scan_saves()
        page = {**self.job, 'title': 'Job Application for QA Engineer at example', 'loc': 'Lisbon',
                'body': 'Back to jobs QA Engineer Apply Build automated software tests. Submit application'}
        luna.persist(self.url, self.row, page, self.decision('clean'), self.audit)
        saved = json.loads(self.board.read_text())[self.url]
        self.assertEqual((saved['title'], saved['loc']), ('QA Engineer', 'Remote Europe'))
        found = json.loads(self.google.read_text())[0]
        self.assertEqual((found['title'], found['loc']), (page['title'], 'Lisbon'))
        self.assertEqual(bodies.load()[self.url]['body'], self.job['body'])

    def test_a_page_tab_title_is_cut_to_the_job_title(self):
        greenhouse = 'https://job-boards.greenhouse.io/example/jobs/123'
        ashby = 'https://jobs.ashbyhq.com/example-labs/11111111-1111-1111-1111-111111111111'
        title = luna.posting_title
        self.assertEqual(title(greenhouse, 'Job Application for QA Engineer at Example'), 'QA Engineer')
        self.assertEqual(title(greenhouse, 'Job Application for Tester at Scale at Example Labs'), 'Tester at Scale')
        self.assertEqual(title(greenhouse, 'QA Engineer at Example'), 'QA Engineer at Example')
        self.assertEqual(title(ashby, 'Test Lead @ Example Labs', 'example-labs'), 'Test Lead')
        self.assertEqual(title(ashby, 'Tester @ night shift', 'example-labs'), 'Tester @ night shift')
        for board, employer in (('base-power', 'Base Power Company'), ('rivianvw.tech', 'Rivian and Volkswagen Group'),
                                ('g2i', 'G2i Inc.'), ('union-tech', 'Union Technologies')):
            self.assertEqual(title(ashby, f'Test Lead @ {employer}', board), 'Test Lead')
        self.assertEqual(title(ashby, 'Tester @ Base camp', 'union-tech'), 'Tester @ Base camp')
        self.assertEqual(title(ashby, 'Test Lead @ Example Labs'), 'Test Lead @ Example Labs')
        self.assertEqual(title(self.url, 'Job Application for QA Engineer at Example'),
                         'Job Application for QA Engineer at Example')
        self.assertEqual(title(greenhouse, None), '')

    def test_a_gupy_workday_or_rippling_tab_title_is_cut_to_the_job_title(self):
        title = luna.posting_title
        gupy = 'https://example.gupy.io/jobs/123'
        self.assertEqual(title(gupy, 'Job Page | Analista de QA - Especialista'), 'Analista de QA - Especialista')
        self.assertEqual(title(gupy, 'Analista de Teste | QA'), 'Analista de Teste | QA')
        self.assertEqual(title(gupy, 'Job Page | '), 'Job Page | ')
        workday = 'https://example.wd1.myworkdayjobs.com/example/job/remote/qa-engineer_JR1'
        self.assertEqual(title(workday, 'Associate Quality Engineer - Example Careers'), 'Associate Quality Engineer')
        self.assertEqual(title(workday, 'Careers'), 'Careers')
        self.assertEqual(title(workday, 'Manager - Early Careers Program'), 'Manager - Early Careers Program')
        rippling = 'https://ats.rippling.com/example-careers/jobs/885d1896-3610-428a-b008-9dcadfbbcc48'
        job_first = ' QA Engineer \n Example Careers\n\nQA Engineer\n\nQA Engineer\nAt Example we test.'
        board_first = 'Careers at Example\nQuality Engineer\nQuality Engineer\nAbout the role'
        self.assertEqual(title(rippling, 'Example Careers | Example Inc', 'example-careers', job_first), 'QA Engineer')
        self.assertEqual(title(rippling, 'Careers at Example | Example llc', '', board_first), 'Quality Engineer')
        self.assertEqual(title(rippling, 'QA Engineer | Example Careers', '', 'Example Careers\nQA Engineer\nQA Engineer'),
                         'QA Engineer')
        self.assertEqual(title(rippling, 'Example Careers | Example Inc'), 'Example Careers | Example Inc')
        job_list = 'Job openings\nHere are our current job openings.\n4 roles across'
        self.assertEqual(title(rippling, 'Job openings | Example, Inc.', '', job_list), 'Job openings | Example, Inc.')
        self.assertEqual(title(rippling, 'QA Engineer', '', job_first.replace('QA Engineer', 'Tester')), 'QA Engineer')

    def test_the_report_shows_the_job_title_of_a_row_saved_with_a_page_tab_title(self):
        greenhouse = 'https://job-boards.greenhouse.io/example/jobs/123'
        ashby = 'https://jobs.ashbyhq.com/example-labs/11111111-1111-1111-1111-111111111111'
        board = json.loads(self.board.read_text())
        base = next(iter(board.values()))
        board[greenhouse] = dict(base, src='greenhouse', title='Job Application for Senior QA Engineer at Example', loc='')
        board[ashby] = dict(base, src='ashby', company='example-labs', title='Senior QA Engineer @ Example Labs')
        self.board.write_text(json.dumps(board))
        rows = {row['url']: row for row in report.load()}
        self.assertEqual((rows[greenhouse]['title'], rows[ashby]['title']), ('Senior QA Engineer', 'Senior QA Engineer'))

    def test_a_first_read_with_no_scan_text_saves_the_page_text(self):
        luna.persist(self.url, self.row, self.job, self.decision('clean'), self.audit)
        self.assertEqual(bodies.load()[self.url]['body'], self.job['body'])

    def test_a_first_read_with_no_scan_text_records_no_scan_text(self):
        luna.persist(self.url, self.row, self.job, self.decision('clean'), self.audit)
        self.assertEqual(review_decisions.load()[self.url]['scan_fingerprints'], [])

    def test_changed_content_downgrades_positive_review_to_check(self):
        luna.persist(self.url,self.row,self.job,self.decision('clean'),self.audit)
        cache=bodies.load()
        bodies.put(cache,self.url,{**self.job,'body':'Now requires office attendance in another country.'})
        bodies.save(cache)
        row=report.load()[0]
        self.assertEqual(row['bucket'],'check')
        self.assertIn('refresh Agent review',' '.join(row['soft']))


if __name__=='__main__':
    unittest.main()
