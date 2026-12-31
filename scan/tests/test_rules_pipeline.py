"""Rules, judge, rejudge and discovery regressions, on an example QA profile."""

import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import scan_fixture

discover, judge, rejudge, rules = scan_fixture.load(
    "discover", "judge", "rejudge", "rules")


class ClassificationTests(unittest.TestCase):
    def test_advertised_market_and_broader_hiring_are_distinct(self):
        for location, body, outside in [
            ("Bengaluru, India", "Office attendance encouraged.", True),
            ("US - United States", "Remote in the United States. EEA/UK Privacy Notice.", True),
            ("Toronto, Canada", "Join colleagues in North America, EMEA and APAC.", True),
            ("Mexico / Argentina / Brazil", "Remote within locations.", False),
            ("London", "Remote applicants in Portugal are welcome.", False),
            ("Remote", "Hiring countries to be confirmed.", False),
            ("Japan", "Work from anywhere.", False),
        ]:
            with self.subTest(location=location):
                self.assertEqual(rules.advertised_elsewhere(location, "Senior QA", body), outside)

    def test_non_software_quality_and_unrelated_roles_share_one_bucket(self):
        for reason in (rules.NOT_QA_REASON, rules.WRONG_ROLE_REASON,
                       rules.PHYSICAL_QUALITY_REASON):
            with self.subTest(reason=reason):
                self.assertEqual(judge.bucket_for([], [reason]), "notqa")

    def test_food_quality_systems_manager_is_not_software_qa(self):
        bucket, hard, soft = judge.judge(dict(title="Quality Systems Manager",
            loc="Remote - Brazil", country="BR", remote=True,
            body="Own Food Safety training, HACCP, SQF and 21 CFR Part 111 compliance."))
        self.assertEqual(bucket, "notqa")
        self.assertEqual(hard, [])
        self.assertIn(rules.PHYSICAL_QUALITY_REASON, soft)

    def test_software_quality_in_regulated_industry_is_not_excluded(self):
        bucket, _, soft = judge.judge(dict(title="Senior Quality Systems Engineer",
            loc="Remote - Brazil", country="BR", remote=True,
            body="Build test automation with Playwright for our food safety software."))
        self.assertEqual(bucket, "clean")
        self.assertNotIn(rules.PHYSICAL_QUALITY_REASON, soft)

    def test_generic_quality_systems_title_alone_does_not_prove_physical_work(self):
        self.assertFalse(rules.physical_quality_role("Quality Systems Manager",
            "Own product quality and coordinate engineering improvements."))

    def test_senior_quality_titles_are_at_the_requested_level(self):
        for title in (
            "Senior SDET - GovTech Industry (Brazil)",
            "Senior QA Engineer (Remote-Brazil)",
            "Sr. QA Automation",
            "Staff Software Engineer, Quality Engineering",
            "Principal Test Architect",
            "Test Architect – Regression & Quality Strategy",
            "QA Lead",
            "QA Engineering Manager",
        ):
            with self.subTest(title=title):
                self.assertIsNotNone(rules.TITLE_OK.search(title))
        self.assertIsNone(rules.TITLE_OK.search(
            "Customer Success Manager, Consumer Product Testing Platform"))
        self.assertIsNone(rules.TITLE_OK.search(
            "Senior Customer Success Manager, Consumer Product Testing Platform"))

    def test_explicit_remote_country_is_not_a_brazil_eligible_unknown(self):
        for location in ("Remote - US", "Remote, Poland", "India - Remote",
                         "India", "Remote - Cyprus", "Remote (United States)"):
            with self.subTest(location=location):
                hard, soft = rules.geo_verdict(location, "", "", remote=True)
                self.assertTrue(hard)
                self.assertFalse(soft)
        hard, soft = rules.geo_verdict("Remote - Brazil", "", "", remote=True)
        self.assertEqual((hard, soft), ([], []))

    def test_title_and_body_us_restrictions_survive_a_remote_location(self):
        hard, _ = rules.geo_verdict("remote", "", "", "Senior SDET [Remote-US]",
                                    remote=True)
        self.assertEqual(hard, ["title scopes remote to US"])
        self.assertTrue(any(name == "US-only remote" and rx.search(
            "You may work from anywhere you like in the U.S.")
            for name, rx in rules.HARD))

    def test_us_agency_equipment_is_not_a_clean_brazil_match(self):
        bucket, hard, soft = judge.judge({
            "title": "Sr. Automation Tester with IRS GFE required",
            "loc": "Brazil", "country": "BR", "remote": True, "body": ""})
        self.assertEqual(bucket, "check")
        self.assertEqual(hard, [])
        self.assertIn("US agency equipment requirement needs checking", soft)


class BroaderHiringTests(unittest.TestCase):
    def test_conflicting_hiring_evidence_is_worth_a_glance(self):
        cases = [
            ("Santiago / Latin America", "CL", "Candidates should be based in Latin America."),
            ("Bogotá", "CO", "Only accepting candidates from LATAM."),
            ("Canada", "CA", "We recruit Brazilian talent for our LATAM strategy."),
            ("Santiago, Chile", "CL", "Our teams are remote and distributed throughout the US and Latam."),
            ("India", "", "We hire globally and work remotely from the location we choose."),
        ]
        for loc, country, body in cases:
            with self.subTest(loc=loc):
                bucket, hard, soft = judge.judge(dict(title="Senior QA Engineer",
                    loc=loc, country=country, body=body, remote=True))
                self.assertEqual(bucket, "check")
                self.assertEqual(hard, [])
                self.assertTrue(any("confirm Brazil eligibility" in s for s in soft))

    def test_worldwide_customers_do_not_override_country(self):
        bucket, _, _ = judge.judge(dict(title="Senior QA Engineer", loc="India",
            country="IN", remote=True, body="Our customers are worldwide. We are a global remote-first organization."))
        self.assertEqual(bucket, "country")

    def test_legal_and_title_restrictions_still_apply(self):
        for title, body in [("Senior QA Engineer [Remote-US]", "We hire globally."),
                            ("Senior QA Engineer", "We hire globally. US work authorization to work in the United States is required.")]:
            bucket, hard, _ = judge.judge(dict(title=title, loc="Remote, US",
                country="US", remote=True, body=body))
            self.assertIn(bucket, ("country", "blocked"))
            self.assertTrue(hard)

class EuropeanGeographyTests(unittest.TestCase):
    def test_portugal_spain_and_their_cities_are_accepted(self):
        for loc, code in (("Portugal", "PT"), ("Spain", "ES"), ("Lisboa", "PT"),
                          ("Porto", ""), ("Madrid", "ES"), ("Barcelona", "")):
            with self.subTest(loc=loc):
                self.assertEqual(judge.judge(dict(title="Senior QA Engineer", loc=loc,
                    country=code, remote=True, body="Employment only, no contractors."))[0], "clean")

    def test_remote_europe_eu_and_eea_are_accepted(self):
        for loc in ("Europe", "Remote Europe", "EU - Remote", "Remote - EEA"):
            with self.subTest(loc=loc):
                self.assertEqual(judge.judge(dict(title="Senior QA Engineer", loc=loc,
                    country="", remote=True, body="Build software tests."))[0], "clean")

    def test_emea_warrants_portugal_spain_scope_review(self):
        bucket, hard, soft = judge.judge(dict(title="Senior QA Engineer", loc="EMEA",
            country="", remote=True, body="Build software tests."))
        self.assertEqual((bucket, hard), ("check", []))
        self.assertIn("remote EMEA; confirm hiring in Portugal or Spain", soft)

    def test_europe_is_not_accepted_for_a_nonremote_role(self):
        self.assertTrue(rules.geo_verdict("Europe", "", "", remote=False)[0])

    def test_uk_and_other_individual_european_countries_remain_excluded(self):
        for loc, code in (("Remote - UK", "GB"), ("United Kingdom", ""),
                          ("Remote - Germany", "DE"), ("Poland", "PL")):
            with self.subTest(loc=loc):
                self.assertEqual(judge.judge(dict(title="Senior QA Engineer", loc=loc,
                    country=code, remote=True, body="Build software tests."))[0], "country")

    def test_title_scope_respects_new_locations_and_still_rejects_uk_only(self):
        for scope, blocked in (("Portugal", False), ("Spain", False), ("Europe", False),
                               ("UK and Europe", False), ("UK", True), ("Germany", True)):
            with self.subTest(scope=scope):
                hard, _ = rules.geo_verdict("Remote", "", "", f"Senior QA [Remote-{scope}]", remote=True)
                self.assertEqual(bool(hard), blocked)

    def test_body_remote_uk_and_europe_expands_uk_office_location(self):
        bucket, hard, soft = judge.judge(dict(title="Staff QA Engineer", loc="United Kingdom",
            country="", remote=True, body="Remote first within the UK and Europe."))
        self.assertEqual((bucket, hard), ("check", []))
        self.assertTrue(any("Portugal/Spain eligibility" in s for s in soft))

    def test_explicit_uk_residence_requirement_is_not_overridden(self):
        for body in ("Must be based in the UK. Remote Europe team.",
                     "This role is UK-only.", "Remote only in the United Kingdom."):
            with self.subTest(body=body):
                bucket, _, _ = judge.judge(dict(title="Senior QA Engineer", loc="Remote Europe",
                    country="", remote=True, body=body))
                self.assertEqual(bucket, "country")


class ProcessingTests(unittest.TestCase):
    def test_rejudge_does_not_reopen_a_closed_google_posting(self):
        url = "https://jobs.lever.co/example/00000000-0000-0000-0000-000000000000"
        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d) / "google-seen.json"
            old = {"url": url, "title": "Senior QA Engineer", "bucket": "closed",
                   "closed": "2026-09-24", "hard": [], "soft": []}
            path.write_text(json.dumps([old]))
            store = {url: {"title": old["title"], "loc": "Brazil", "body": ""}}
            with mock.patch.object(rejudge, "GOOGLE", path):
                rows, done, skipped = rejudge.rejudge_google(store, [], [])
            self.assertEqual((rows, done, skipped), ([old], 0, 0))

    def test_discovery_reports_a_failed_github_page(self):
        with mock.patch.object(discover, "gh_search", return_value=None):
            slugs, complete = discover.harvest("jobs.lever.co", discover.BOARDS["lever"][1])
        self.assertEqual(slugs, set())
        self.assertFalse(complete)


if __name__ == "__main__":
    unittest.main()
