"""The header records a whole workflow finish, never a partial refresh."""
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

import report
import runlog


class CompletionTests(unittest.TestCase):
    def render_with_runs(self, rows):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "runs.json"
            path.write_text(json.dumps(rows))
            with mock.patch.object(runlog, "F", path), \
                 mock.patch.object(report.config, "TIMEZONE", "America/Fortaleza"):
                return report.job_finished_html()

    def test_report_and_source_updates_do_not_advance_completion(self):
        label = self.render_with_runs([
            {"kind": "daily", "ok": True, "when": "2026-10-08T11:25:00+00:00"},
            {"kind": "boards", "ok": True, "when": "2026-10-09T07:56:00-03:00"},
            {"kind": "report", "ok": True, "when": "2026-10-09T08:10:00-03:00"},
        ])
        self.assertIn("08 Oct 2026 · 08:25", label)
        self.assertIn('datetime="2026-10-08T08:25:00-03:00"', label)
        self.assertNotIn("09 Oct", label)

    def test_no_completion_is_inferred_from_a_report(self):
        label = self.render_with_runs([
            {"kind": "report", "ok": True, "when": "2026-10-09T08:10:00-03:00"}])
        self.assertIn("job finished at: —", label)
        self.assertNotIn("<time", label)

    def test_latest_failed_finish_is_visible(self):
        label = self.render_with_runs([
            {"kind": "daily", "ok": True, "when": "2026-10-08T08:25:00-03:00"},
            {"kind": "daily", "ok": False, "when": "2026-10-09T08:25:00-03:00"},
        ])
        self.assertIn("09 Oct 2026 · 08:25", label)
        self.assertIn("with errors", label)

    def test_missing_timezone_does_not_display_a_guessed_time(self):
        label = self.render_with_runs([
            {"kind": "daily", "ok": True, "when": "2026-10-09T08:25:00"}])
        self.assertNotIn("<time", label)


if __name__ == "__main__":
    unittest.main()
