"""The daily run says when the Claude login ended, and warns before it ends."""
import contextlib
import datetime
import io
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import scan_fixture

claude_login, runlog = scan_fixture.load("claude_login", "runlog")
SCAN = pathlib.Path(__file__).resolve().parents[1]
NOW = datetime.datetime(2026, 12, 30, 9, 0, tzinfo=datetime.timezone.utc)


def answer(**fields):
    """A stand-in for subprocess.run that prints this `claude auth status` answer."""
    return lambda *_command, **_options: mock.Mock(stdout=json.dumps(fields))


class LoginStateTests(unittest.TestCase):
    def test_a_login_that_is_gone_or_past_its_end_is_not_logged_in(self):
        for fields in (dict(loggedIn=False), dict(loggedIn=True, loginExpiresAt="2026-12-30T08:59:00.000Z")):
            with self.subTest(fields=fields):
                logged_in, text, _days = claude_login.state(NOW, answer(**fields))
                self.assertIs(logged_in, False)
                self.assertIn("claude auth login", text)

    def test_a_login_that_ends_soon_is_a_warning_with_the_day(self):
        logged_in, text, days = claude_login.state(NOW, answer(loggedIn=True, loginExpiresAt="2027-01-01T15:23:38.602Z"))
        self.assertEqual((logged_in, days), (True, 2))
        self.assertIn("01 Jan 2027", text)
        self.assertIn("claude auth login", text)
        logged_in, text, days = claude_login.state(NOW, answer(loggedIn=True, loginExpiresAt="2027-01-27T15:23:38.602Z"))
        self.assertEqual((logged_in, days), (True, 28))
        self.assertNotIn("claude auth login", text)

    def test_no_answer_from_the_cli_is_not_a_failed_login(self):
        def missing(*_command, **_options):
            raise FileNotFoundError("claude")

        def slow(*_command, **_options):
            raise subprocess.TimeoutExpired("claude", 30)

        for run in (missing, slow, answer(version="2"), lambda *_c, **_o: mock.Mock(stdout="not json")):
            self.assertIsNone(claude_login.state(NOW, run)[0])
        self.assertEqual(claude_login.state(NOW, answer(loggedIn=True))[0], True)

    def run_main(self, state):
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(runlog, "F", pathlib.Path(directory) / "runs.json"), \
                mock.patch.object(runlog, "LOCK", pathlib.Path(directory) / ".runs.lock"), \
                mock.patch.object(claude_login, "state", return_value=state), \
                contextlib.redirect_stdout(io.StringIO()):
            return claude_login.main(), runlog.load()

    def test_the_step_records_the_login_and_fails_only_when_it_is_gone(self):
        code, runs = self.run_main((False, claude_login.NOT_LOGGED_IN, None))
        self.assertEqual((code, runs[-1]["kind"], runs[-1]["ok"], runs[-1]["why"]),
                         (1, "login", False, claude_login.NOT_LOGGED_IN))
        code, runs = self.run_main((True, "The Claude login ends on 01 Jan 2027.", 2))
        self.assertEqual((code, runs[-1]["ok"], runs[-1]["days_left"]), (0, True, 2))
        self.assertEqual(self.run_main((None, "The Claude CLI gave no login state.", None)), (0, []))

    def test_the_daily_run_checks_the_login_before_the_chrome_steps(self):
        text = (SCAN / "daily-agent.sh").read_text()
        self.assertIn('step 60 claude_login.py >>"$PUMP_LOG" 2>&1 || fail', text)
        self.assertLess(text.index("claude_login.py"), text.index("linkedin_scan.py"))
        self.assertLess(text.index("claude_login.py"), text.index("harvest.py"))
        self.assertIn("'login': (40, login)", (SCAN / "check_steps.py").read_text())
        self.assertIn("login", runlog.KINDS)


if __name__ == "__main__":
    unittest.main()
