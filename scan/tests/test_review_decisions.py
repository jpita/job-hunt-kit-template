import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import scan_fixture

judge, reviews = scan_fixture.load("judge", "review_decisions")


class ReviewedClassificationTests(unittest.TestCase):
    def test_old_geography_review_expires_for_newly_accepted_portugal(self):
        job=dict(url="https://example.com/jobs/qa", title="Senior QA Engineer",
                 loc="Portugal", country="PT", remote=True, body="Build automated software tests.")
        with tempfile.TemporaryDirectory() as directory:
            path=pathlib.Path(directory)/"reviews.json"
            path.write_text(json.dumps({reviews.identity(job['url']):dict(
                fingerprint=reviews.fingerprint(job),bucket="country",hard=[],
                soft=[reviews.PREFIX+"country","Portugal was outside the old scope."])}))
            with mock.patch.object(reviews,"F",path):
                self.assertIsNone(reviews.match(job))
                self.assertEqual(judge.judge(job)[0],"clean")

    def test_lever_responsibilities_are_part_of_reviewed_content(self):
        body = judge.lever_body(dict(descriptionPlain="Company application process.",
            lists=[dict(text="Responsibilities", content="<ul><li>Build automated software tests.</li></ul>")]))
        self.assertIn("Company application process.", body)
        self.assertIn("Responsibilities", body)
        self.assertIn("Build automated software tests.", body)

    def test_review_survives_same_content_and_expires_when_it_changes(self):
        job = dict(url="https://example.com/jobs/123", title="Corporate Quality Assurance Manager",
                   loc="Remote", body="Food manufacturing QA, HACCP.", remote=True)
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "reviews.json"
            soft = [reviews.PREFIX + "role", "Food quality rather than software testing."]
            path.write_text(json.dumps({reviews.identity(job['url']):dict(
                fingerprint=reviews.fingerprint(job), bucket="role", hard=[], soft=soft)}))
            with mock.patch.object(reviews, "F", path):
                canonical_soft = [reviews.PREFIX + "notqa", soft[1]]
                self.assertEqual(judge.judge(job), ("notqa", [], canonical_soft))
                self.assertEqual(judge.bucket_for([], soft), "notqa")
                changed = {**job, "body": "Software test automation with Playwright."}
                self.assertIsNone(reviews.match(changed))
                self.assertEqual(judge.judge(changed)[0], "clean")

    def test_a_review_stands_for_the_page_text_and_for_the_scan_text(self):
        url = "https://jobs.lever.co/example/00000000-0000-0000-0000-000000000001"
        page = dict(url=url, title="QA Engineer", loc="Remote", remote=True,
                    body="Back to jobs QA Engineer Remote Apply Test software. Submit application")
        scan = {**page, "body": "Test software."}
        edited = {**page, "body": "Test software in the Berlin office."}
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "reviews.json"
            path.write_text(json.dumps({reviews.identity(url): dict(
                fingerprint=reviews.fingerprint(page), bucket="clean", hard=[], soft=[reviews.PREFIX + "clean"])}))
            with mock.patch.object(reviews, "F", path):
                self.assertTrue(reviews.match(page))
                self.assertIsNone(reviews.match(scan))
                self.assertTrue(reviews.accept(url, [reviews.fingerprint(scan)]))
                self.assertFalse(reviews.accept(url, [reviews.fingerprint(scan), reviews.fingerprint(page)]))
                self.assertFalse(reviews.accept("https://jobs.lever.co/example/unknown", ["x"]))
                saved = reviews.load()[url]
                self.assertEqual(saved["scan_fingerprints"], [reviews.fingerprint(scan)])
                self.assertEqual(saved["fingerprint"], reviews.fingerprint(page))
                self.assertEqual(reviews.match(scan)["bucket"], "clean")
                self.assertEqual(judge.judge(scan)[0], "clean")
                self.assertTrue(reviews.match(page))
                self.assertIsNone(reviews.match(edited))
                self.assertFalse(reviews.covers(None, scan))
                self.assertFalse(reviews.covers({}, scan))
                for number in range(reviews.KEPT + 3):
                    reviews.accept(url, [f"print-{number:02d}"])
                kept = reviews.load()[url]["scan_fingerprints"]
                self.assertEqual(len(kept), reviews.KEPT)
                self.assertEqual(kept[-1], f"print-{reviews.KEPT + 2:02d}")

    BOARD = ("Build automated software tests for the payments platform with Playwright and Python. "
             "Own the release checks for the mobile apps and the public API. Work with the product "
             "engineers to find defects before a release, and report the test results every week.")

    def test_the_board_text_of_a_posting_was_read_before_when_the_page_text_holds_all_of_it(self):
        board = dict(title="QA Engineer", loc="Remote, Brazil", body=self.BOARD)
        page = dict(title="Job Application for QA Engineer at Example", loc="",
                    body="Back to jobs QA Engineer Remote, Brazil Apply " + self.BOARD.replace(", ", " , ").upper()
                         + " Submit application")
        self.assertTrue(reviews.read_before(board, page))
        for change in (dict(body=self.BOARD + " New: three days each week in the office."),
                       dict(body=self.BOARD.replace("every week", "every day")),
                       dict(loc="Remote, India"), dict(title="QA Manager"),
                       dict(body="Test software.")):
            with self.subTest(change=change):
                self.assertFalse(reviews.read_before({**board, **change}, page))
        # The page text is not inside the board text, so a page read is new text for a board review.
        self.assertFalse(reviews.read_before(page, board))

    def test_a_saved_exclusion_stands_while_every_quoted_line_is_in_the_posting(self):
        job = dict(title="QA Engineer", loc="Berlin", body=self.BOARD + " Candidates must reside in Germany.")
        item = dict(bucket="country", evidence=["Candidates must  reside in germany", "QA Engineer", "Berlin"])
        self.assertTrue(reviews.evidence_stands(item, job))
        self.assertFalse(reviews.evidence_stands(item, {**job, "body": self.BOARD}))
        # A positive review keeps its result only against the text it read.
        self.assertFalse(reviews.evidence_stands({**item, "bucket": "clean", "scan_fingerprints": []}, job))
        # Saved before scan texts were recorded: the first scan text is accepted on the quoted lines.
        self.assertTrue(reviews.evidence_stands({**item, "bucket": "clean"}, job))
        self.assertFalse(reviews.evidence_stands({**item, "bucket": "clean"}, {**job, "body": self.BOARD}))
        self.assertFalse(reviews.evidence_stands({**item, "bucket": "closed"}, job))
        self.assertFalse(reviews.evidence_stands({**item, "evidence": []}, job))
        self.assertFalse(reviews.evidence_stands({**item, "evidence": ["Berlin"]}, job))
        self.assertFalse(reviews.evidence_stands({**item, "evidence": [*item["evidence"], "Accept cookies"]}, job))
        self.assertFalse(reviews.evidence_stands(None, job))

    def test_a_review_is_carried_to_the_board_text_only_when_it_read_all_of_that_text(self):
        url = "https://jobs.lever.co/example/00000000-0000-0000-0000-000000000001"
        other = url[:-1] + "2"
        board = dict(url=url, title="QA Engineer", loc="Remote, Brazil", body=self.BOARD)
        page = dict(url=url, title="Job Application for QA Engineer at Example", loc="",
                    body="Back to jobs QA Engineer Remote, Brazil Apply " + self.BOARD + " Submit application")
        edited = {**board, "body": self.BOARD + " New: three days each week in the office."}
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "reviews.json"
            path.write_text(json.dumps({url: dict(fingerprint=reviews.fingerprint(page), bucket="clean"),
                                        other: dict(fingerprint="another text", bucket="clean")}))
            with mock.patch.object(reviews, "F", path):
                before = path.read_bytes()
                self.assertEqual(reviews.carry([(url, page, edited), (other, {**page, "url": other}, board),
                                                ("https://jobs.lever.co/example/unknown", page, board)]), [])
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(reviews.carry([(url, page, board)]), [url])
                self.assertEqual(reviews.load()[url]["scan_fingerprints"], [reviews.fingerprint(board)])
                self.assertEqual(reviews.match(board)["bucket"], "clean")
                self.assertIsNone(reviews.match(edited))
                self.assertEqual(reviews.carry([(url, page, board)]), [])

    def test_greenhouse_alias_and_html_formatting_do_not_lose_review(self):
        old = dict(url="https://boards.greenhouse.io/example/jobs/12345",
                   title="QA Engineer", loc="Brazil", body="<p>Test software.</p>")
        new = {**old, "url":"https://job-boards.greenhouse.io/example/jobs/12345", "body":"Test software."}
        self.assertEqual(reviews.identity(old['url']), reviews.identity(new['url']))
        self.assertEqual(reviews.fingerprint(old), reviews.fingerprint(new))
        self.assertNotEqual(reviews.fingerprint(old), reviews.fingerprint({**old, "loc":"India"}))


if __name__ == "__main__":
    unittest.main()
