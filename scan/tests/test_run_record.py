"""The run history keeps every kind of run."""
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import scan_fixture

runlog = scan_fixture.load("runlog")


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


if __name__ == "__main__":
    unittest.main()
