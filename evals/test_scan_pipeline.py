"""Fixture evals for the scan pipeline. No live Chrome and no model CLI."""
import json
import os
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class ScanPipelineEvals(unittest.TestCase):
    def test_change_check_skips_live_evals_by_default(self):
        text = (ROOT / "evals/check_changes.py").read_text()
        self.assertIn('JOBKIT_LIVE_EVALS', text)
        self.assertIn('test_postings.py', text)
        self.assertIn('test_qa.py', text)

    def test_daily_steps_have_deadlines_and_stop_chrome(self):
        text = (ROOT / "scan/daily-agent.sh").read_text()
        self.assertIn("step 3600 google_scan.py", text)
        self.assertIn("step 3600 verify.py", text)
        self.assertIn("step 3600 scan_agent.py --since", text)
        self.assertIn('pkill -f "$SCAN_DIR/chrome_pump.sh"', text)
        self.assertIn('pkill -f "$SCAN_DIR/chrome_bridge.py"', text)

    def test_the_daily_scan_does_not_run_at_background_priority(self):
        # Measured 28-12-2026: the save of one review takes 3.9 s at standard priority and
        # 16.3 s at background priority, and the review step has a fixed time budget.
        text = (ROOT / "scan/launchd/job-scan.plist.template").read_text()
        self.assertIn("<key>ProcessType</key>\n    <string>Standard</string>", text)

    def test_pump_stops_when_the_session_folder_is_gone(self):
        text = (ROOT / "scan/chrome_pump.sh").read_text()
        self.assertIn('while [[ -d $DIR && ! -f $DIR/finished && ! -f $DIR/stopped ]]', text)
        self.assertNotIn("get_page_text only for individual LinkedIn", text)

    def test_personal_settings_stay_in_the_ignored_profile(self):
        ignore = (ROOT / ".gitignore").read_text()
        self.assertIn("/me/", ignore)
        template = (ROOT / "templates/me/search.py").read_text()
        self.assertIn("CHROME_PROFILE_EMAIL", template)
        self.assertIn("HIDE_AGGREGATORS", template)
        self.assertNotRegex(template, r"[\w.+-]+@(?!example\.)[\w-]+\.\w+")
        shared = (ROOT / "scan/config.py").read_text()
        self.assertIn("JOBKIT_ME", shared)

    def test_chrome_fixture_page_carries_links_and_json_ld(self):
        import sys
        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory) / "me"
            profile.mkdir()
            (profile / "search.py").write_text(
                'NAME=""\nTIMEZONE="UTC"\nPORT=8777\nROLE_NOUN="role"\nTARGET_LABEL="target"\n'
                'HOME_LABEL="home"\nROLE_GATE=r".*"\nTARGET_TITLE=r".*"\nEXCLUDE_TITLES=r"(?!)"\n'
                'LOWER_LEVEL=r"(?!)"\nHOME_PLACES=r"Exampleland"\nHOME_COUNTRY_CODES=["ZZ"]\n'
                'GOOGLE_QUERIES=[]\n')
            os.environ["JOBKIT_ME"] = str(profile)
            sys.path.insert(0, str(ROOT / "scan"))
            import chrome_bridge
            markup = ('<title>Role</title><a href="https://jobs.example/apply">Apply</a>'
                      '<script type="application/ld+json">{"@type":"JobPosting","title":"Role"}</script>'
                      '<pre>Role\n\nApplications  closed\nCopy link</pre>')
            fixture = Path(directory) / "pages.json"
            fixture.write_text(json.dumps({"https://jobs.example/1": {"status": 200, "body": markup}}))
            page = chrome_bridge._fixture_page(str(fixture), "https://jobs.example/1")
        self.assertEqual(page["http_status"], 200)
        self.assertEqual(page["links"][0]["text"], "Apply")
        self.assertTrue(page["json_ld"])
        self.assertIn("\nApplications closed\nCopy link", page["body"])
