"""Rows that a board read closes for a reason, rule words, pay ranges and the rules queue."""
import contextlib
import datetime
import io
import json
import pathlib
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import scan_fixture

compensation, rule_reports, rules, rules_queue, scan = scan_fixture.load(
    "compensation", "rule_reports", "rules", "rules_queue", "scan")

TODAY = datetime.date.today()
DAY = lambda ago: str(TODAY - datetime.timedelta(days=ago))


def link(slug, number):
    return f"https://jobs.lever.co/{slug}/{number:08d}-1111-1111-1111-111111111111"


def posting(slug, number, title="Senior QA Engineer"):
    """One job as the Lever API gives it."""
    return {"text": title, "hostedUrl": link(slug, number), "categories": {"location": "Remote LATAM"},
            "workplaceType": "remote", "descriptionPlain": "Build automated software tests with Playwright."}


def row(slug, last_seen):
    return dict(title="Senior QA Engineer", company=slug, src="lever", loc="Remote LATAM", home=True,
                date=DAY(30), posted="", last_seen=last_seen, blocked=[], check=[], pay="")


class BoardReadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        self.seen = self.root / "board-seen.json"
        self.gone = self.root / "boards-gone.json"

    def read_boards(self, boards):
        """Run the board scan. A board answers with its list of jobs, or with an HTTP status number."""
        def answer(request, timeout=None):
            slug = request.full_url.split("/postings/")[1].split("?")[0]
            if isinstance(boards[slug], int):
                raise urllib.error.HTTPError(request.full_url, boards[slug], "error", None, None)
            return io.BytesIO(json.dumps(boards[slug]).encode())

        companies = self.root / "companies.txt"
        companies.write_text("".join(f"lever:{slug}\n" for slug in boards))
        with mock.patch.multiple(scan, SEEN=self.seen, BOARD_LOG=self.root / "boards-read.json",
                                 BOARDS_GONE=self.gone, COMPANIES=companies, DELAY=0), \
             mock.patch.object(scan.urllib.request, "urlopen", side_effect=answer), \
             mock.patch.object(scan.salary_rates, "refresh"), mock.patch.object(scan.salary_boards, "observe"), \
             mock.patch.object(scan.salary_boards, "save"), \
             mock.patch.object(scan.bodies, "load", return_value={}), mock.patch.object(scan.bodies, "save"), \
             mock.patch.object(scan.runlog, "record"), mock.patch.object(scan.sys, "argv", ["scan.py"]), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            scan.main()
        return json.loads(self.seen.read_text())

    def test_a_board_that_answers_404_for_7_days_closes_its_rows(self):
        url = link("gone", 1)
        self.seen.write_text(json.dumps({url: row("gone", DAY(20)), link("live", 1): row("live", DAY(7))}))
        boards = {"gone": 404, "live": [posting("live", 1)]}
        # The first 404 is recorded. The rows stay open.
        rows = self.read_boards(boards)
        self.assertNotIn("closed", rows[url])
        self.assertEqual(json.loads(self.gone.read_text()), {"lever:gone": str(TODAY)})
        # 6 days of 404 are not enough.
        self.gone.write_text(json.dumps({"lever:gone": DAY(6)}))
        self.assertNotIn("closed", self.read_boards(boards)[url])
        self.gone.write_text(json.dumps({"lever:gone": DAY(7)}))
        rows = self.read_boards(boards)
        self.assertEqual(rows[url]["closed"], str(TODAY))
        self.assertEqual(rows[url]["closure_evidence"],
                         {"board_not_found": True, "since": DAY(7), "proof": f"board answers 404 since {DAY(7)}"})
        self.assertNotIn("closed", rows[link("live", 1)])

    def test_the_rows_open_again_when_the_board_answers(self):
        url = link("gone", 1)
        closed = dict(row("gone", DAY(20)), closed=DAY(1),
                      closure_evidence={"board_not_found": True, "since": DAY(8)})
        self.seen.write_text(json.dumps({url: closed}))
        self.gone.write_text(json.dumps({"lever:gone": DAY(8)}))
        rows = self.read_boards({"gone": [posting("gone", 1)]})
        self.assertNotIn("closed", rows[url])
        self.assertNotIn("closure_evidence", rows[url])
        self.assertEqual(json.loads(self.gone.read_text()), {})

    def test_a_board_error_that_is_not_404_closes_nothing(self):
        url = link("down", 1)
        self.seen.write_text(json.dumps({url: row("down", DAY(20))}))
        self.gone.write_text(json.dumps({"lever:down": DAY(9)}))
        rows = self.read_boards({"down": 503})
        self.assertNotIn("closed", rows[url])
        self.assertEqual(json.loads(self.gone.read_text()), {"lever:down": DAY(9)})

    def test_a_listed_job_whose_title_left_the_role_filter_is_not_called_absent(self):
        listed, absent = link("example", 1), link("example", 2)
        self.seen.write_text(json.dumps({listed: row("example", DAY(1)), absent: row("example", DAY(1))}))
        rows = self.read_boards({"example": [posting("example", 1, title="Account Executive")]})
        self.assertEqual(rows[listed]["closure_evidence"],
                         {"current_board_read": True, "still_listed": True,
                          "title_outside_role_filter": "Account Executive"})
        self.assertEqual(rows[listed]["title"], "Senior QA Engineer")
        self.assertEqual(rows[absent]["closure_evidence"], {"current_board_read": True, "target_absent": True})


class RuleWordTests(unittest.TestCase):
    def test_itar_is_a_word_and_not_a_part_of_another_word(self):
        clearance = dict(rules.HARD)["security clearance"]
        for text in ("Tests of military systems.", "Militaria and limitar"):
            self.assertIsNone(clearance.search(text), text)
        for text in ("This role is subject to ITAR.", "EAR/ITAR controls apply", "a security clearance is required"):
            self.assertIsNotNone(clearance.search(text), text)

    def test_a_range_with_one_k_is_read_in_thousands(self):
        for text, shown, low, high in (("$150-180k", "$150k - $180k", 150000, 180000),
                                       ("€55-70K", "€55K - €70K", 55000, 70000),
                                       ("$150k-180k", "$150k - $180k", 150000, 180000)):
            self.assertEqual(rules.salary("", f"The salary range is {text} per year."), shown)
            for found in (compensation.extract(pay=text), compensation.extract(body=f"Salary range: {text}")):
                self.assertEqual([(item["min"], item["max"]) for item in found], [(low, high)])
        # Small figures with no k stay as they are.
        self.assertEqual(rules.salary("", "The salary is $15-18 per hour."), "")
        self.assertEqual([(i["min"], i["max"]) for i in compensation.extract(pay="$400-2k")], [(400.0, 2000.0)])


class RulesQueueTests(unittest.TestCase):
    def test_done_closes_the_reports_under_the_reason_that_the_queue_shows(self):
        with tempfile.TemporaryDirectory() as directory:
            with mock.patch.object(rule_reports, "F", pathlib.Path(directory) / "rule-reports.json"):
                item = dict(url="https://jobs.example/1", company="example", title="Role", bucket_now="clean",
                            expected="", note="", date="2026-12-01", open=True)
                rule_reports.save([dict(item, reasons=["old reason"], last_check={"issues": ["wrong role"]}),
                                   dict(item, reasons=[]), dict(item, reasons=["other"])])
                with contextlib.redirect_stdout(io.StringIO()) as shown:
                    rules_queue.show(rule_reports.load(), False)
                for reason in ("wrong role", rule_reports.NO_REASON, "other"):
                    self.assertIn(f"1x  {reason}", shown.getvalue())
                self.assertEqual(rule_reports.resolve("wrong role"), 1)
                self.assertEqual(rule_reports.resolve(rule_reports.NO_REASON), 1)
                self.assertEqual([entry["open"] for entry in rule_reports.load()], [False, False, True])


if __name__ == "__main__":
    unittest.main()
