"""The watchdog trusts the run lock only while the process that made it is alive."""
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

import chrome_tabs
import watchdog


class RunLockTests(unittest.TestCase):
    def check(self, files):
        with tempfile.TemporaryDirectory() as folder:
            state = pathlib.Path(folder)
            lock = state / ".daily.lock"
            lock.mkdir()
            for name, text in files.items():
                (lock / name).write_text(text)
            with mock.patch.object(watchdog.config, "STATE", state), \
                 mock.patch.object(watchdog.runlog, "F", state / "runs.json"), \
                 mock.patch.object(watchdog.notify, "notify") as notify:
                watchdog.main()
            return notify.call_args.args[0]

    def test_live_owner_counts_as_running(self):
        me = str(os.getpid())
        self.assertEqual(self.check({"pid": me + "\n", "started": chrome_tabs.born(me) + "\n"}),
                         "Job scan still running")

    def test_lock_without_start_time_counts_as_running(self):
        self.assertEqual(self.check({"pid": str(os.getpid())}), "Job scan still running")

    def test_reused_pid_is_not_a_running_scan(self):
        self.assertEqual(self.check({"pid": str(os.getpid()), "started": "Thu Jan  1 00:00:00 1970"}),
                         "Job scan did not run today")

    def test_dead_owner_is_not_a_running_scan(self):
        with mock.patch.object(watchdog.chrome_tabs, "alive", return_value=False):
            self.assertEqual(self.check({"pid": "1"}), "Job scan did not run today")


if __name__ == "__main__":
    unittest.main()
