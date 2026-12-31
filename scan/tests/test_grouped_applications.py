"""Applications must survive regional duplicates and newly discovered URLs."""
import atexit
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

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
os.environ.setdefault("JOBKIT_ME", str(_me))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import bodies
import marks
import report
import review_decisions
import rule_reports
import serve


AD = ' '.join(f'word{i}' for i in range(80))


class GroupedApplicationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = pathlib.Path(tmp.name)
        self.board = root/'board.json'
        self.google = root/'google.json'
        self.google.write_text('[]')
        self.urls = ['https://jobs.ashbyhq.com/circle/'+str(i) for i in range(3)]
        self.other = 'https://jobs.ashbyhq.com/other/1'
        self.different = 'https://jobs.ashbyhq.com/circle/designer'
        self.data = {u: dict(company='circle', title='Senior Quality Engineer',
                            blocked=['location: Canada'], check=[], date='2026-10-07')
                     for u in self.urls}
        self.data[self.other] = {**self.data[self.urls[0]], 'company':'other'}
        self.data[self.different] = {**self.data[self.urls[0]], 'title':'Designer'}
        self.write_board()
        for obj, name, value in ((report,'BOARD',self.board), (report,'GOOGLE',self.google),
                                 (marks,'F',root/'feedback.json')):
            patch = mock.patch.object(obj, name, value)
            patch.start(); self.addCleanup(patch.stop)
        for obj in (review_decisions, rule_reports):
            patch = mock.patch.object(obj, 'load', return_value={} if obj is review_decisions else [])
            patch.start(); self.addCleanup(patch.stop)

    def write_board(self):
        self.board.write_text(json.dumps(self.data))

    def rows(self):
        return {r['url']:r for r in report.load()}

    def test_group_click_saves_variants_and_preserves_manual_notes(self):
        marks.set_fields(self.urls[1], verdict='good', note='My interview note')
        marks.set_fields(self.urls[2], state='wont', note='Not this regional opening')
        rejected = marks.load()[self.urls[2]]
        serve.set_mark(self.urls[0], state='applied')
        saved = marks.load()
        self.assertEqual(saved[self.urls[0]]['state'], 'applied')
        self.assertEqual(saved[self.urls[1]]['state'], 'applied')
        self.assertEqual(saved[self.urls[1]]['note'], 'My interview note')
        self.assertEqual(saved[self.urls[1]]['verdict'], 'good')
        self.assertEqual(saved[self.urls[2]], rejected)
        self.assertNotIn(self.other, saved)
        self.assertNotIn(self.different, saved)

    def test_existing_application_covers_future_urls_and_closed_history(self):
        marks.set_fields(self.urls[0], state='applied')
        self.data[self.urls[0]]['closed'] = '2026-10-07'
        new = 'https://jobs.ashbyhq.com/circle/new-copy'
        self.data[new] = {**self.data[self.urls[1]], 'title':' Senior Quality Engineer '}
        self.write_board()
        self.save_texts({self.urls[0]: ('Canada', AD), new: ('Brazil', AD), self.other: ('Canada', AD)})
        rows = self.rows()
        self.assertEqual(rows[new]['state'], 'applied')
        self.assertEqual(rows[new]['bucket'], 'handled')
        self.assertNotEqual(rows[self.other]['bucket'], 'handled')
        self.assertNotEqual(rows[self.different]['bucket'], 'handled')

    def test_reopening_group_clears_application_aliases_but_keeps_wont(self):
        current = 'https://job-boards.greenhouse.io/circle/jobs/123'
        legacy = 'https://boards.greenhouse.io/circle/jobs/123'
        self.data[current] = self.data[self.urls[0]].copy()
        self.write_board()
        marks.set_fields(legacy, state='applied', note='Original application')
        marks.set_fields(self.urls[0], state='applied')
        marks.set_fields(self.urls[2], state='wont', note='Separate rejection')
        serve.set_mark(self.urls[1], state='')
        saved = marks.load()
        self.assertEqual(saved[legacy]['state'], '')
        self.assertEqual(saved[legacy]['note'], 'Original application')
        self.assertEqual(saved[self.urls[0]]['state'], '')
        self.assertEqual(saved[self.urls[2]]['state'], 'wont')
        self.assertNotEqual(self.rows()[self.urls[1]]['bucket'], 'handled')

    def test_regional_wont_does_not_hide_other_variants(self):
        marks.set_fields(self.urls[0], state='wont')
        self.assertNotEqual(self.rows()[self.urls[1]]['bucket'], 'handled')

    def save_texts(self, texts):
        path = pathlib.Path(self.board).parent / 'bodies.json.gz'
        patch = mock.patch.object(bodies, 'F', path)
        patch.start(); self.addCleanup(patch.stop)
        cache = {}
        for url, (loc, body) in texts.items():
            bodies.put(cache, url, dict(title='Senior Quality Engineer', loc=loc, country='', remote=True, body=body))
        bodies.save(cache)

    def test_a_wont_covers_a_repost_with_the_same_text_and_no_other_link_of_the_role(self):
        repost, regional, edited = self.urls[1], self.urls[2], 'https://jobs.ashbyhq.com/circle/edited'
        self.data[edited] = self.data[self.urls[0]].copy()
        self.write_board()
        text = AD + ' Candidates must reside in Canada.'
        self.save_texts({self.urls[0]: ('Canada', text), repost: ('Canada', text), regional: ('Brazil', text),
                         edited: ('Canada', text + ' Now open to Latin America.'),
                         self.other: ('Canada', text)})
        marks.set_fields(self.urls[0], state='wont', note='Not for me')
        rows = self.rows()
        self.assertEqual((rows[repost]['state'], rows[repost]['bucket']), ('wont', 'handled'))
        for url in (regional, edited, self.other, self.different):
            with self.subTest(url=url):
                self.assertNotEqual(rows[url]['bucket'], 'handled')
        self.assertEqual(marks.load().get(repost), None)

    def test_reopening_a_repost_covered_by_a_wont_reopens_it(self):
        repost = self.urls[1]
        text = AD + ' Candidates must reside in Canada.'
        self.save_texts({self.urls[0]: ('Canada', text), repost: ('Canada', text)})
        marks.set_fields(self.urls[0], state='wont', note='Not for me')
        row = self.rows()[repost]
        serve.set_mark(repost, state='', context=dict(company=row['company'], title=row['title'], state=row['state'],
                                                      urls=[self.urls[0], repost]))
        self.assertNotEqual(self.rows()[repost]['bucket'], 'handled')
        self.assertEqual(marks.load()[self.urls[0]]['note'], 'Not for me')

    def test_duplicate_click_preserves_original_application_date(self):
        marks.set_fields(self.urls[0], state='applied', note='Original submission')
        original = marks.load()
        original[self.urls[0]]['date'] = '2026-09-17'
        marks.save(original)
        serve.set_mark(self.urls[1], state='applied')
        self.assertEqual(marks.load()[self.urls[0]], original[self.urls[0]])


if __name__ == '__main__':
    unittest.main()
