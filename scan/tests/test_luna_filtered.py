"""A Luna review is archived separately from a manual rejection/application."""
import atexit
import os
import pathlib
import sys
import tempfile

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

import json
import pathlib
import tempfile
import unittest
from unittest import mock

import marks
import report


class LunaFilteredTests(unittest.TestCase):
    def test_filtered_mark_round_trip_and_reopen_preserve_verdict(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(marks, 'F', pathlib.Path(tmp)/'feedback.json'):
            url = 'https://jobs.lever.co/example/job-id'
            marks.set_fields(url, verdict='good', state='luna_filtered', note='Luna: country restriction')
            entry = marks.load()[url]
            self.assertTrue(marks.is_handled(entry))
            self.assertIn('reopen', report.actions(dict(url=url, **entry)))
            marks.set_fields(url, state='')
            self.assertFalse(marks.is_handled(marks.load()[url]))
            self.assertEqual(marks.load()[url]['verdict'], 'good')

    def test_filtered_jobs_have_their_own_archive_section(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            urls = ['https://jobs.lever.co/example/'+str(i) for i in range(3)]
            board = {u: dict(company='example', title='Senior QA Engineer '+str(i),
                     blocked=['location: United States'], check=[], date='2026-10-07')
                     for i, u in enumerate(urls)}
            (root/'board.json').write_text(json.dumps(board))
            (root/'google.json').write_text('[]')
            with mock.patch.object(report, 'BOARD', root/'board.json'), \
                 mock.patch.object(report, 'GOOGLE', root/'google.json'), \
                 mock.patch.object(report.scan_agent_state, 'load', return_value={}), \
                 mock.patch.object(report.rule_reports, 'load', return_value=[]), \
                 mock.patch.object(marks, 'load', return_value={
                     urls[0]:dict(state='luna_filtered', note='Luna finding: wrong country'),
                     urls[1]:dict(state='applied'), urls[2]:dict(state='wont')}):
                rows = report.load()
            self.assertEqual([r['bucket'] for r in rows], ['luna_filtered', 'handled', 'handled'])
            main = report.render(rows, '2026-10-07', sections=report.MAIN)
            archive = report.render(rows, '2026-10-07', sections=report.ASIDE, aside=False)
            self.assertNotIn(urls[0], main)
            self.assertIn('<span class="section-name">Excluded by Agent</span>', archive)
            self.assertIn('AGENT FILTERED', archive)
            self.assertIn('Luna finding: wrong country', archive)
            self.assertIn(urls[0], archive)


if __name__ == '__main__':
    unittest.main()
