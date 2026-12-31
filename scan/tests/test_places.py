"""The place rules: what a posting names, and whether that settles it."""
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import scan_fixture

places, rules = scan_fixture.load("places", "rules")
LONG = "You own test automation for our product and work with the whole team. " * 3


class SettleTests(unittest.TestCase):
    def settle(self, loc, body=LONG, title="Senior QA Engineer", **job):
        arrangement = job.pop("arrangement", "")
        return places.settle(dict(title=title, loc=loc, body=body, **job), None, arrangement)[0]

    def test_a_named_place_abroad_with_no_remote_work_is_elsewhere(self):
        for loc in ("Taipei", "Hybrid / Bengaluru, KA, India", "San Jose, CA", "Sevilla, Colombia office"):
            with self.subTest(loc=loc):
                self.assertEqual(self.settle(loc), "home" if "Sevilla" in loc else "elsewhere")

    def test_words_that_are_not_an_offer_of_remote_work_change_nothing(self):
        for text in ("Superior remote sensing from orbit.", "Hold a remote pilot certificate and fly it.",
                     "This is not a remote role.", "You debug remote devices.", "Our product serves customers worldwide."):
            with self.subTest(text=text):
                self.assertEqual(self.settle("San Jose, CA", LONG + text), "elsewhere")

    def test_any_offer_of_remote_work_keeps_the_job_in_view(self):
        for text in ("You can work from home.", "This role is remote.", "We hire globally.",
                     "Candidates across Latin America are welcome.", "Work from the European Union region is required."):
            with self.subTest(text=text):
                self.assertEqual(self.settle("Taipei", LONG + text), "")
        self.assertEqual(self.settle("Taipei", remote=True), "")
        self.assertEqual(self.settle("Taipei", body=""), "")

    def test_a_remote_only_country_counts_when_the_job_is_remote(self):
        self.assertEqual(self.settle("Remote, Argentina"), "valid")
        self.assertEqual(self.settle("Buenos Aires", arrangement="remote"), "valid")
        self.assertEqual(self.settle("Buenos Aires"), "elsewhere")
        self.assertEqual(self.settle("Hybrid / Colombia"), "elsewhere")
        self.assertEqual(self.settle("Remote, Japan"), "")

    def test_a_residence_or_work_permit_rule_for_that_country_is_not_a_match(self):
        for text in ("You must reside in Argentina.", "Applicants must be authorized to work in Argentina.",
                     "Open to residents of Argentina.", "Argentina only."):
            with self.subTest(text=text):
                self.assertEqual(self.settle("Remote, Argentina", LONG + text), "")
        self.assertEqual(self.settle("Remote, Argentina", LONG + "Must reside in the United States."), "")

    def test_home_with_no_remote_label_asks_about_the_arrangement_only(self):
        self.assertEqual(self.settle("São Paulo, Brazil"), "home")
        self.assertEqual(self.settle("Remote / Brazil"), "valid")

    def test_no_place_settles_nothing(self):
        for loc in ("", ", ", "Remote", "Remote Role", "Hybrid", "Multiple locations"):
            with self.subTest(loc=loc):
                self.assertEqual(self.settle(loc), "")


class FindTests(unittest.TestCase):
    def find(self, url, body, loc="", row=None):
        return places.find(dict(url=url, title="QA Engineer", body=body, loc=loc), row)

    def test_the_page_header_gives_a_place_the_scan_did_not_save(self):
        for url, body, place in (
                ("https://job-boards.greenhouse.io/a/jobs/1", "Back to jobs\nQA Engineer\nTaipei\nApply\nText", "Taipei"),
                ("https://jobs.ashbyhq.com/a/1", "QA Engineer\nLocation\nToronto\nEmployment Type\nFull time\nLocation Type\nRemote\nDepartment", "Remote / Toronto"),
                ("https://a.gupy.io/jobs/1", "Apply\nQA Engineer\nWork model: Remote\nText", "Remote / Brazil"),
                ("https://apply.workable.com/a/j/1", "QA Engineer\n\nHybridDevelopment\n\nGhent, Belgium\nOVERVIEW\n", "Hybrid / Ghent, Belgium"),
                ("https://jobs.lever.co/a/1", "QA Engineer\nRemote\nThis is a U.S. based remote position.", "Remote / United States")):
            with self.subTest(url=url):
                self.assertEqual(self.find(url, body), place)

    def test_a_saved_place_stays_and_takes_the_remote_label_of_the_page_or_the_board(self):
        url = "https://job-boards.greenhouse.io/a/jobs/1"
        self.assertEqual(self.find(url, "Text\n#LI-Remote", loc="Colombia"), "Remote / Colombia")
        self.assertEqual(self.find(url, "Text\n#LI-Remote #LI-Hybrid", loc="Colombia"), "Colombia")
        self.assertEqual(self.find(url, "Text", loc="", row=dict(loc="Colombia", remote=True)), "Remote / Colombia")
        self.assertEqual(self.find(url, "Text", loc="Hybrid / Colombia", row=dict(remote=True)), "Hybrid / Colombia")

    def test_a_bot_check_is_not_a_posting(self):
        self.assertTrue(places.walled("Just a moment...", ""))
        self.assertTrue(places.walled("QA Engineer", "Verify you are human by completing the action below."))
        self.assertFalse(places.walled("QA Engineer", "We build access denied screens."))


class AdvertisedElsewhereTests(unittest.TestCase):
    def test_a_region_named_outside_a_hiring_offer_does_not_make_the_place_unclear(self):
        text = "Employees must be citizens of a NATO or European Union member state under export rules."
        self.assertTrue(rules.advertised_elsewhere("Remote / Pasadena, CA", "QA Engineer", text))
        self.assertTrue(rules.advertised_elsewhere("Remote / Ireland", "QA Engineer", "We serve clients in the US, Europe and the UK."))
        self.assertFalse(rules.advertised_elsewhere("Remote / Ireland", "QA Engineer", "We hire in Ireland and Portugal."))
        self.assertFalse(rules.advertised_elsewhere("Remote", "QA Engineer", ""))


if __name__ == "__main__":
    unittest.main()
