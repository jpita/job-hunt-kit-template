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
        for text in ("You can work from home.", "Praca zdalna.", "This role is remote.", "We hire globally.",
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

    def test_the_page_repeating_its_own_label_is_not_a_hiring_offer(self):
        self.assertEqual(self.settle("EMEA - Israel", "QA Engineer\nLocation\nEMEA - Israel\nEmployment Type\n" + LONG), "elsewhere")
        self.assertEqual(self.settle("EMEA - Israel", "Location\nEMEA - Israel\n" + LONG + "We hire across Europe."), "")

    def test_home_with_no_remote_label_asks_about_the_arrangement_only(self):
        self.assertEqual(self.settle("São Paulo, Brazil"), "home")
        self.assertEqual(self.settle("Remote / Brazil"), "valid")

    def test_no_place_settles_nothing(self):
        for loc in ("", ", ", "Remote", "Remote Role", "Hybrid", "Multiple locations"):
            with self.subTest(loc=loc):
                self.assertEqual(self.settle(loc), "")


    def test_a_named_restriction_to_another_country_stops_a_match(self):
        for text in ("Candidates must be based in Chile.", "You must be based in the United Kingdom."):
            with self.subTest(text=text):
                self.assertEqual(self.settle("Remote, Argentina", LONG + text), "")
        self.assertEqual(self.settle("Remote, Argentina", LONG + "You must be based close to us in spirit."), "valid")

    def test_the_questions_of_the_application_form_are_not_the_posting(self):
        form = "\nCreate a Job Alert\nAre you authorized to work in the United States?\nMust you reside in Argentina?"
        self.assertEqual(self.settle("Remote, Argentina", LONG * 4 + form), "valid")

    def test_other_words_for_remote_work_in_the_location(self):
        for loc in ("Work from home", "WFH", "Home based", "Distributed", "Virtual", "Telecommute"):
            with self.subTest(loc=loc):
                self.assertEqual(self.settle(loc), "")
        self.assertEqual(self.settle("Work At Home-Connecticut"), "")

    def test_a_job_that_also_hires_at_home_is_never_a_wrong_country(self):
        for text in ("This role can be based in Toronto or São Paulo.", "Eligible countries:\n- Germany\n- Portugal\n",
                     "You can work in a remote location.", "This is a remote site reliability role."):
            with self.subTest(text=text):
                self.assertEqual(self.settle("Toronto", LONG + text), "")

    def test_a_perk_a_tool_or_a_no_is_not_an_offer_of_remote_work(self):
        for text in ("One day per week Work From Home flexibility", "Remote work is not an option for this position.",
                     "Work from home two days a week.", "Hybrid: 3 days in the office and 2 days remote.",
                     "A one-time stipend towards at-home office set-up for all employees", "A $500 home office stipend.",
                     "Deep work can be done from anywhere, but we believe teams are built in person.",
                     "Python to control bench instruments remotely (PyVISA)", "We are a globally distributed team of 100+."):
            with self.subTest(text=text):
                self.assertEqual(self.settle("Toronto", LONG + text), "elsewhere")
        for text in ("You can work from anywhere.", "Work fully remote, with 2 days of travel each month.", "Work 4 days a week, fully remote.",
                     "A 4 day week fully remote", "Overlap of 4 hours with our team, working remotely.",
                     "This role can be done remotely.", "We offer remote work.", "Work from home or from our office."):
            with self.subTest(text=text):
                self.assertEqual(self.settle("Toronto", LONG + text), "")

    def test_a_list_of_places_to_live_in_is_a_restriction(self):
        text = LONG + "Team members may live in the following locations: Mexico, El Salvador or Colombia."
        self.assertEqual(self.settle("Remote - International", text, title="LATAM QA Engineer"), "")
        self.assertEqual(self.settle("Remote - International", text.replace("Mexico", "Brazil"), title="LATAM QA Engineer"), "valid")

    def test_the_remote_flag_of_a_board_does_not_undo_a_hybrid_label(self):
        job = dict(title="QA Engineer", loc="Hybrid / Folsom, CA", body=LONG, remote=True)
        self.assertEqual(places.settle(job)[0], "elsewhere")
        self.assertEqual(places.settle(dict(job, loc="Folsom, CA"))[0], "")

    def test_el_salvador_is_not_the_brazilian_city(self):
        self.assertEqual(self.settle("San Salvador, El Salvador"), "elsewhere")
        self.assertEqual(self.settle("Salvador, Bahia"), "home")

    def test_a_place_marked_remote_outweighs_a_hybrid_label_beside_it(self):
        self.assertEqual(self.settle("Hybrid / Argentina: Remote"), "valid")
        self.assertEqual(self.settle("Hybrid / Toronto; Canada - Remote"), "")
        self.assertEqual(self.settle("Hybrid Remote / Toronto"), "elsewhere")
        self.assertEqual(self.settle("Hybrid / Toronto"), "elsewhere")

    def test_the_title_gives_the_market_only_when_the_location_names_none(self):
        self.assertEqual(self.settle("Remote - International", title="LATAM QA Engineer"), "valid")
        for loc in ("Remote / Yerevan, Armenia", "Remote / Accra, Ghana"):
            with self.subTest(loc=loc):
                self.assertEqual(self.settle(loc, title="QA Engineer, LATAM accounts"), "")


class DecideTests(unittest.TestCase):
    def test_an_exclusion_with_a_checked_quote_stands(self):
        for bucket in ("country", "onsite", "blocked", "notqa"):
            value = dict(bucket=bucket, access_status="live", location_eligible="no", arrangement="remote", software_qa="yes")
            job = dict(title="Senior QA Engineer", loc="Remote, Argentina", body=LONG)
            self.assertIs(places.decide(job, value, None), value)


class SettledPlaceTests(unittest.TestCase):
    def decide(self, loc, body, arrangement="unclear"):
        import unittest.mock
        shared = unittest.mock.Mock()
        shared.evidence_registry.return_value = {"e1": dict(field="title", text="QA Engineer")}
        shared.resolve_evidence.return_value = ["QA Engineer"]
        value = dict(bucket="check", access_status="live", location_eligible="unclear", software_qa="yes", arrangement=arrangement,
                     legal_restriction=False, reason="Unclear.", evidence_ids=["e1"])
        return places.decide(dict(title="QA Engineer", loc=loc, body=body), value, shared)["bucket"]

    def test_a_time_zone_to_live_in_is_a_place_abroad(self):
        self.assertEqual(self.decide("Remote / Boston", "Must be located in the PST/MST timezone."), "country")
        self.assertEqual(self.decide("Remote / Boston", "Must be based in the Pacific time zone."), "country")
        for loc, body in (("Remote / Boston", "Must be located in the PST or EST time zone."),
                          ("Remote / Boston", "Must be located in the Pacific or Eastern time zone."),
                          ("Remote / Boston", "You do not need to be located in the Pacific time zone."),
                          ("Remote / Boston", "You overlap with the PST time zone."), ("Remote / Boston", "Must be located in the EST time zone."),
                          ("Remote / Brazil", "Must be located in the PST/MST timezone.")):
            self.assertNotEqual(self.decide(loc, body), "country")

    def test_an_office_job_at_home_is_not_a_wrong_country(self):
        self.assertEqual(self.decide("Hybrid / São Paulo, Brazil", "Test the product.", "onsite"), "onsite")
        self.assertEqual(self.decide("Hybrid / São Paulo, Brazil", "Test the product."), "onsite")
        self.assertEqual(self.decide("Hybrid / São Paulo, Brazil", "You can work remotely from anywhere in Brazil."), "check")
        for text in ("You can choose hybrid or remote.", "Remote option available.", "Join our fully remote team.",
                     "We create more jobs each year. You can work remotely.",
                     "More jobs at Acme\nQA Engineer\nThis job is remote friendly."):
            self.assertEqual(self.decide("Hybrid / São Paulo, Brazil", text), "check")
        self.assertEqual(self.decide("Hybrid / São Paulo, Brazil", LONG * 4 + "\nMore jobs\nQA Analyst (Remote)"), "onsite")
        self.assertEqual(self.decide("São Paulo, Brazil", "Test the product.", "onsite"), "check")

    def test_a_remote_choice_in_the_location_line_counts_under_a_hybrid_label(self):
        self.assertEqual(self.decide("Hybrid / Santa Clara, CA", "Location: Santa Clara, CA / Remote, US. Test the product."), "check")
        self.assertEqual(self.decide("Hybrid / Santa Clara, CA", "Location: Santa Clara, CA. Test the product."), "country")
        self.assertEqual(self.decide("Hybrid / Santa Clara, CA", "You will join a fully remote QA team."), "check")
        self.assertEqual(self.decide("Hybrid / Santa Clara, CA", "As a fully remote employer, we pay local rates."), "country")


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

    def test_the_place_is_read_whatever_the_words_around_it(self):
        smart = "https://jobs.smartrecruiters.com/a/1"
        for url, body, place in (
                ("https://job-boards.greenhouse.io/a/jobs/1", "Back to jobs\nQA Engineer\nCambridge, UK\nStart your application\nText", "Cambridge, UK"),
                ("https://a.breezy.hr/p/1", "Company\nQA Engineer\nSingapore, SGFull-Time\nJob Openings\nText", "Singapore, SG"),
                ("https://a.breezy.hr/p/2", "QA at Acme\nKaunas, LTFull-TimeLithuania€3,500 / Month\nJob OpeningsQA at Acme\nText", "Kaunas, LT"),
                ("https://a.breezy.hr/p/3", "QA at Acme\nEngineeringFull-Time\nJob OpeningsQA at Acme\nText", ""),
                ("https://a.recruitee.com/o/1", "Jobs\nQA Engineer\nRemote\nCork, Munster, Ireland\nJob details", "Remote / Cork, Munster, Ireland"),
                ("https://a.recruitee.com/o/1", "QA Engineer\nZdalnie\nKraków, małopolskie, Polska\nOpis", "Remote / Kraków, małopolskie, Polska"),
                ("https://a.teamtailor.com/jobs/1", "Share page\nSAAS · CIO · BUDAPEST\nQA Engineer\nText", "Budapest"),
                ("https://jobs.example.com/1", "Openings\nQA Engineer\nLOCATIONSAN FRANCISCO, CA\nAbout", "SAN FRANCISCO, CA"),
                (smart, "QA Engineer\nFull-time\nI'm interested\nText\nQA Engineer\nLviv, Ukraine\nQA Engineer\nToronto, Canada\nFull-time\nI'm interested",
                 "Toronto, Canada"),
                (smart, "QA Engineer\nToàn thời gian\nText\nQA Engineer\nTân Bình, Hồ Chí Minh, Việt Nam\nToàn thời gian\nTôi quan tâm",
                 "Tân Bình, Hồ Chí Minh, Việt Nam"),
                ("https://jobs.example.com/1", "Menu\nText\nAvailable in\nRedlands, CA\nJob Category\nIT", "Redlands, CA")):
            with self.subTest(body=body):
                self.assertEqual(self.find(url, body), place)

    def test_words_near_the_title_that_only_look_like_a_place(self):
        far = "We test software for many teams.\n" * 60
        for body in ("QA Engineer\nAbout US\nText", "QA Engineer\nWe opened a new site in Toronto, Canada\nText",
                     "QA Engineer\nBank of America\nText", "QA Engineer\nAir Canada\nText", "QA Engineer\nCanada Systems, Inc.\nText",
                     "QA Engineer\nApply\nText\nSimilar jobs\nQA Engineer\nKyiv, Ukraine\nApply",
                     "Search\nLocations\nSingapore\nUnited States\nQA Engineer\nText",
                     "QA Engineer\nOur team in India builds the product\nText",
                     "QA Engineer\nText\n" + far + "Similar jobs\nQA Engineer\nKyiv, Ukraine\nApply"):
            with self.subTest(body=body[:60]):
                self.assertEqual(self.find("https://jobs.example.com/1", body), "")

    def test_a_saved_place_stays_and_takes_the_remote_label_of_the_page_or_the_board(self):
        url = "https://job-boards.greenhouse.io/a/jobs/1"
        self.assertEqual(self.find(url, "Text\n#LI-Remote", loc="Colombia"), "Remote / Colombia")
        self.assertEqual(self.find(url, "Text\n#LI-Remote #LI-Hybrid", loc="Colombia"), "Colombia")
        self.assertEqual(self.find(url, "Text", loc="", row=dict(loc="Colombia", remote=True)), "Remote / Colombia")
        self.assertEqual(self.find(url, "Text", loc="Hybrid / Colombia", row=dict(remote=True)), "Hybrid / Colombia")

    def test_a_lever_page_glues_the_place_to_the_department(self):
        url = "https://jobs.lever.co/a/1"
        for line, place in (("Cebu, PhilippinesUS – US /Full Time /Remote", "Remote / Cebu, Philippines"),
                            ("USOthers /Full-Time /Remote", "Remote / US"),
                            ("Foster City, CAManufacturing Operations – AHMO /Full-Time /On-Site", "Hybrid / Foster City, CA"),
                            ("MinskIDT Corporation – Technology DW /Quality Assurance /On-Site", "Hybrid / Minsk"),
                            ("RemoteR&D - Quality Assurance /Full Time /Remote", "Remote")):
            with self.subTest(line=line):
                self.assertEqual(self.find(url, "QA Engineer\n" + line + "\n\tAPPLY FOR THIS JOB\nText"), place)

    def test_a_phrase_or_the_job_title_is_not_a_place(self):
        greenhouse = "https://job-boards.greenhouse.io/a/jobs/1"
        self.assertEqual(self.find(greenhouse, "Back to jobs\nQA Engineer\nApply\nAbout us"), "")
        for line in ("Location: See below", "Location: Flexible working hours"):
            self.assertEqual(self.find("https://jobs.example.com/1", "QA Engineer\n" + line + "\nText"), "")
        self.assertEqual(self.find("https://jobs.example.com/1", "Welcome\nLocation: Toronto, Canada\nText"), "Toronto, Canada")

    def test_the_pronoun_us_is_not_the_united_states(self):
        url = "https://jobs.example.com/1"
        self.assertEqual(self.find(url, "Come build with us - remote", loc="Remote"), "Remote")
        self.assertEqual(self.find(url, "Remote-first: Work from anywhere in India.", loc="Remote"), "Remote / India")
        for text in ("Remote within the U.S.", "Fully remote - U.S.", "Remote (US)"):
            self.assertEqual(self.find(url, text, loc="Remote"), "Remote / United States")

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
        self.assertTrue(rules.advertised_elsewhere("Remote / India", "QA Engineer", "Remote-first: Work from anywhere in India."))
        self.assertTrue(rules.advertised_elsewhere(
            "Remote / Japan", "QA Engineer", "Work from anywhere: think flexible within your country, not borderless."))
        self.assertTrue(rules.advertised_elsewhere(
            "Remote / London", "QA Engineer", "QA Engineer\nLondonEngineering - EU /Full-Time /Remote\n\tAPPLY FOR THIS JOB\nText"))
        self.assertFalse(rules.advertised_elsewhere("Remote / Pakistan", "QA Engineer", "What you get: Work from anywhere"))
        self.assertFalse(rules.advertised_elsewhere("Remote / Ireland", "QA Engineer", "Eligible countries:\n- Germany\n- Portugal"))


if __name__ == "__main__":
    unittest.main()
