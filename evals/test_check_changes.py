"""The change check must report a failed revision as failed on every call."""
import contextlib
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_changes

SUITE = """import unittest


class Sample(unittest.TestCase):
    def test_sample(self):
        self.assertTrue({result})
"""


class ChangeCheckTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        for name in ("scan/tests", "evals", "templates/me", "me"):
            (self.root / name).mkdir(parents=True)
        for name, value in (("ROOT", self.root), ("ME", self.root / "me"),
                            ("STATE", self.root / "me/scan/change-checks"), ("SKILL", self.root / "skill")):
            patcher = patch.object(check_changes, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(check_changes.time, "sleep")
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)

    def write_suite(self, result):
        (self.root / "scan/tests/test_sample.py").write_text(SUITE.format(result=result))

    def check(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = check_changes.main()
        return code, output.getvalue().strip()

    def test_a_failed_revision_stays_failed_until_the_code_changes(self):
        self.write_suite(False)
        self.assertEqual(self.check(), (1, "Failed test_sample.py"))
        self.assertEqual(self.check(), (1, "Failed test_sample.py"))
        self.write_suite("not False")
        self.assertEqual(self.check(), (0, "Passed"))

    def test_a_passed_revision_is_not_run_again(self):
        self.write_suite(True)
        self.assertEqual(self.check(), (0, "Passed"))
        with patch.object(check_changes.subprocess, "run") as run:
            self.assertEqual(self.check(), (0, "Passed"))
        run.assert_not_called()

    def test_a_stopped_run_does_not_leave_an_old_result(self):
        self.write_suite(True)
        self.assertEqual(self.check(), (0, "Passed"))
        self.write_suite("not False")
        with patch.object(check_changes.subprocess, "run", side_effect=KeyboardInterrupt):
            self.assertRaises(KeyboardInterrupt, self.check)
        self.write_suite(True)
        self.assertEqual(self.check(), (0, "Passed"))

    def test_files_that_still_change_are_not_reported_as_passed(self):
        self.write_suite(True)
        self.sleep.side_effect = lambda seconds: self.write_suite("not False")
        self.assertEqual(self.check(), (2, "Files are still changing. Run again."))


if __name__ == "__main__":
    unittest.main()
