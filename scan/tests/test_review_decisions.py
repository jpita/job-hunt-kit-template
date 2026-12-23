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

    def test_greenhouse_alias_and_html_formatting_do_not_lose_review(self):
        old = dict(url="https://boards.greenhouse.io/example/jobs/12345",
                   title="QA Engineer", loc="Brazil", body="<p>Test software.</p>")
        new = {**old, "url":"https://job-boards.greenhouse.io/example/jobs/12345", "body":"Test software."}
        self.assertEqual(reviews.identity(old['url']), reviews.identity(new['url']))
        self.assertEqual(reviews.fingerprint(old), reviews.fingerprint(new))
        self.assertNotEqual(reviews.fingerprint(old), reviews.fingerprint({**old, "loc":"India"}))


if __name__ == "__main__":
    unittest.main()
