"""A step that records a failure also fails, and the run history keeps every kind of run."""
import contextlib
import io
import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import scan_fixture

runlog, scan = scan_fixture.load("runlog", "scan")
SCAN = pathlib.Path(__file__).resolve().parents[1]


class HistoryTests(unittest.TestCase):
    def test_report_rebuilds_do_not_push_the_scans_out_of_the_history(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            with mock.patch.object(runlog, "F", root / "runs.json"), \
                    mock.patch.object(runlog, "LOCK", root / ".runs.lock"):
                runlog.record("daily", True, number=0)
                runlog.record("boards", False, why="first")
                for number in range(runlog.KEEP + 30):
                    runlog.record("report", True, number=number)
                for number in range(1, runlog.KEEP + 5):
                    runlog.record("daily", True, number=number)
                runs = runlog.load()
        kinds = [run["kind"] for run in runs]
        self.assertEqual(kinds.count("report"), runlog.KEEP_OF["report"])
        self.assertEqual(kinds.count("daily"), runlog.KEEP)
        self.assertEqual(kinds.count("boards"), 1)
        self.assertEqual([run["number"] for run in runs if run["kind"] == "report"][-1], runlog.KEEP + 29)
        self.assertEqual([run["number"] for run in runs if run["kind"] == "daily"][0], 5)
        self.assertEqual(runs, sorted(runs, key=lambda run: run["when"]))


class BoardScanExitTests(unittest.TestCase):
    def run_scan(self, boards):
        """Run the board scan where each board answers with a list, or fails with None."""
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            companies = root / "companies.txt"
            companies.write_text("".join(f"lever:{slug}\n" for slug in boards))
            with mock.patch.object(scan, "COMPANIES", companies), \
                 mock.patch.object(scan, "SEEN", root / "board-seen.json"), \
                 mock.patch.object(scan, "BOARD_LOG", root / "boards-read.json"), \
                 mock.patch.dict(scan.SOURCES, {"lever": lambda slug: boards[slug]}), \
                 mock.patch.object(scan.salary_rates, "refresh"), \
                 mock.patch.object(scan.salary_boards, "observe"), \
                 mock.patch.object(scan.salary_boards, "save"), \
                 mock.patch.object(scan.bodies, "load", return_value={}), \
                 mock.patch.object(scan.bodies, "save"), \
                 mock.patch.object(scan.runlog, "record") as record, \
                 mock.patch.object(scan.sys, "argv", ["scan.py"]), \
                 contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                return scan.main(), record.call_args.kwargs["ok"]

    def test_a_scan_where_most_boards_did_not_answer_fails(self):
        self.assertEqual(self.run_scan({"a": None, "b": None, "c": []}), (1, False))
        self.assertEqual(self.run_scan({"a": None, "b": []}), (0, True))
        self.assertEqual(self.run_scan({"a": [], "b": []}), (0, True))
        # A day with no board due is not a failure.
        self.assertEqual(self.run_scan({}), (0, True))


class DailyScriptTests(unittest.TestCase):
    def test_a_failed_step_keeps_the_reason_that_the_step_recorded(self):
        text = (SCAN / "daily-agent.sh").read_text()
        for kind in ("linkedin", "verification", "reported", "boards", "google", "discovery"):
            with self.subTest(kind=kind):
                self.assertIn(f'runlog {kind} --failure-since "$STARTED" || runlog {kind} --failed', text)
                self.assertNotIn(f"fail\n  runlog {kind} --failed", text)
        for script in ("verify.py", "scan.py", "reported_check.py"):
            self.assertIn("sys.exit(main())", (SCAN / script).read_text())


if __name__ == "__main__":
    unittest.main()
