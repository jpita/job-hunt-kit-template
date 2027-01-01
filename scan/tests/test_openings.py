"""One opening shows once. Two openings with the same title both show."""
import json
import time
import unittest
from unittest import mock

from test_report_holes import HolesCase, listing, marks, report, rule_reports, serve


def words(name, count=120):
    return " ".join(f"{name}{i}" for i in range(count))


class OpeningTests(HolesCase):
    def jobs(self, *jobs):
        """Each job: url, company, title, place, ad text, and the fields that decide its section."""
        self.write_board({url: listing(company=company, title=title, loc=loc, **fields)
                          for url, company, title, loc, _, fields in jobs})
        report.bodies.load.return_value = {
            url: dict(title=title, loc=loc, body=body) for url, _, title, loc, body, _ in jobs}

    def rows(self):
        return {r["url"]: r for r in report.one_section(report.load(dashboard=True))}

    def together(self, *jobs):
        self.jobs(*[(f"https://a.example/{i}", *job, {}) for i, job in enumerate(jobs)])
        rows = self.rows()
        return len({r["opening"] for r in rows.values()}) == 1

    def test_the_company_at_the_end_of_a_tab_title_counts(self):
        ad = words("ad")
        self.assertTrue(self.together(("?", "SDET ID100771 | AgileEngine", "", ad),
                                      ("?", "SDET ID100771 | AgileEngine", "", ad + " Salvador")))
        self.assertTrue(self.together(("capgemini-insurance", "Senior Analyst", "Brazil", ad),
                                      ("Capgemini", "Senior Analyst | Capgemini", "", ad + " more")))
        self.assertFalse(self.together(("?", "QA Engineer | Remote", "", ad),
                                       ("?", "QA Engineer | Remote", "", words("other"))))

    def test_other_openings_stay_apart(self):
        ad = words("ad")
        for one, two in (
                (("brillio", "Lead QA - R01571973", "India", ad), ("brillio", "Lead QA - R01571974", "India", ad)),
                (("castelion", "Avionics Test Engineer", "", ad), ("castelion", "Senior Avionics Test Engineer", "", ad)),
                (("?", "SDET | REF#312994", "", ad), ("?", "SDET | REF#312537", "", ad)),
                (("jobgether", "Senior QA Engineer", "Brazil", ad),
                 ("jobgether", "Senior QA Engineer", "Brazil", words("other"))),
                (("acme", "QA Engineer", "", ad), ("other", "QA Engineer", "", ad)),
                (("jobgether", "Not found \u2013 404 error", "", ""), ("jobgether", "Not found \u2013 404 error", "", ""))):
            with self.subTest(one=one[:2], two=two[:2]):
                self.assertFalse(self.together(one, two))

    def test_shared_company_text_does_not_join_two_openings(self):
        company = words("company", 400)
        for own in (70, 35):
            self.assertFalse(self.together(("acme", "Senior QA Engineer", "Brazil", company + " " + words("pay", own)),
                                           ("acme", "Senior QA Engineer", "Brazil", company + " " + words("infra", own))))
        self.assertTrue(self.together(("acme", "Senior QA Engineer", "Peru", company + " based in Peru"),
                                      ("acme", "Senior QA Engineer", "Chile", company + " based in Chile")))

    def test_small_changes_one_after_the_other_do_not_join_two_openings(self):
        ad = [f"ad{i}" for i in range(400)]
        middle = ad[:100] + [f"x{i}" for i in range(24)] + ad[124:]
        last = middle[:200] + [f"y{i}" for i in range(24)] + middle[224:]
        self.jobs(*[(f"https://a.example/{i}", "acme", "SDET", "Brazil", " ".join(text), {})
                    for i, text in enumerate((ad, middle, last))])
        marks.set_fields("https://a.example/0", state="applied")
        self.assertEqual([r["state"] for r in self.rows().values()], ["applied", "applied", ""])

    def test_a_changed_ad_is_compared_again_and_an_unchanged_one_is_not(self):
        ad = words("ad")
        one, two = ("https://a.example/0", "acme", "SDET", "Brazil"), ("https://a.example/1", "acme", "SDET", "Brazil")
        for other, openings in ((ad, 1), (words("other"), 2), (ad, 1)):
            self.jobs((*one, ad, {}), (*two, other, {}))
            first = {url: (r["opening"], r["text"]) for url, r in self.rows().items()}
            self.assertEqual(len({opening for opening, _ in first.values()}), openings)
            rows = [dict(r, opening="", text="") for r in self.rows().values()]
            with mock.patch.object(report.rules, "strip", side_effect=AssertionError("compared again")):
                report.set_openings(rows, report.bodies.load())
            self.assertEqual({r["url"]: (r["opening"], r["text"]) for r in rows}, first)

    def test_too_little_text_joins_nothing(self):
        for text in ("", "Apply now"):
            for place in ("India", "Brazil"):
                self.assertFalse(self.together(("acme", "QA Engineer", "Brazil", text), ("acme", "QA Engineer", place, text)))
        ad = words("ad")
        self.assertFalse(self.together(("flex", "Flex", "", ad), ("flex", "Flex", "", ad)))

    def test_only_the_ad_of_a_linkedin_page_counts(self):
        def page(ad, near):
            return f"Jobs\n{words(near, 90)}\nAbout the job\n{ad}\nSet alert for similar jobs\n{words(near + 'x', 200)}"
        one, two = "https://www.linkedin.com/jobs/view/1/", "https://www.linkedin.com/jobs/view/2/"
        for other, openings in ((words("ad"), 1), (words("other"), 2)):
            self.jobs((one, "acme", "SDET", "", page(words("ad"), "a"), {}), (two, "acme", "SDET", "", page(other, "b"), {}))
            self.assertEqual(len({r["opening"] for r in self.rows().values()}), openings)
        self.jobs((one, "acme", "SDET", "", page(words("ad"), "a"), {}), (two, "acme", "SDET", "", page(words("ad"), "b"), {}))
        marks.set_fields(one, state="wont")
        self.assertEqual(self.rows()[two]["state"], "")
        self.assertTrue(self.rows()[two]["passed_on"])

    def test_a_wont_on_a_page_with_no_title_hides_no_other_job(self):
        self.jobs(("https://a.example/1", "acme", "Careers", "", "", {}),
                  ("https://b.example/2", "other", "Jobs", "", "", {}),
                  ("https://c.example/3", "zed", "Open Positions", "", words("ad"), {}))
        marks.set_fields("https://a.example/1", state="wont")
        self.assertEqual([r["state"] for r in self.rows().values()], ["wont", "", ""])

    def test_a_link_that_waits_for_a_review_is_not_ruled_out_by_its_twin(self):
        rows = [dict(url=str(i), company="acme", title="SDET", opening="x", loc=loc, bucket=bucket, state="",
                     agent_pending=pending) for i, (loc, bucket, pending) in enumerate(
                         (("US", "blocked", False), ("Brazil", "clean", True)))]
        self.assertEqual([(r["bucket"], r["agent_pending"]) for r in report.one_section(rows)], [("clean", True)] * 2)

    def test_an_opening_shows_once_in_its_best_section(self):
        ad = words("ad")
        self.jobs(("https://a.example/1", "acme", "QA Lead", "US", ad, dict(blocked=["US only"])),
                  ("https://a.example/2", "acme", "QA Lead", "Brazil", ad + " Brazil", {}))
        self.assertEqual([r["bucket"] for r in self.rows().values()], ["clean", "clean"])
        page = report.render(report.load(dashboard=True), "2026-12-31", report.MAIN)
        self.assertEqual(page.count('<article class="job'), 1)
        self.assertIn('data-job-url="https://a.example/2"', page)
        self.assertIn("https://a.example/1", page)

    def test_a_reported_link_does_not_take_a_link_for_another_place(self):
        ad = words("ad")
        for place, section in (("Toronto", "clean"), ("India", "reported")):
            self.jobs(("https://a.example/1", "acme", "SDET", "India", ad, {}),
                      ("https://a.example/2", "acme", "SDET", place, ad, {}))
            rule_reports.load.return_value = [dict(url="https://a.example/1", note="no", open=True)]
            self.assertEqual({r["bucket"] for r in self.rows().values()}, {section})

    def test_an_application_covers_the_opening_and_not_every_job_with_that_title(self):
        ad = words("ad")
        self.jobs(("https://a.example/1", "jobgether", "Senior QA Engineer", "Spain", ad, {}),
                  ("https://a.example/2", "jobgether", "Senior QA Engineer", "Brazil", ad + " Brazil", {}),
                  ("https://a.example/3", "jobgether", "Senior QA Engineer", "Brazil", words("other"), {}))
        marks.set_fields("https://a.example/1", state="applied")
        rows = self.rows()
        self.assertEqual([rows[f"https://a.example/{i}"]["state"] for i in (1, 2, 3)], ["applied", "applied", ""])
        self.assertTrue(rows["https://a.example/3"]["application_warning"])

    def test_a_click_marks_only_the_links_of_the_opening(self):
        ad = words("ad")
        self.jobs(("https://a.example/1", "acme", "SDET", "", ad, {}),
                  ("https://a.example/2", "acme", "SDET", "", ad + " two", {}),
                  ("https://a.example/3", "acme", "SDET", "", words("other"), {}))
        page = report.render(report.load(dashboard=True), "2026-12-31", report.MAIN)
        self.assertEqual(page.count('<article class="job'), 2)
        for article in page.split("<article")[1:]:
            self.assertFalse("a.example/1" in article and "a.example/3" in article)

    def test_a_job_like_one_you_passed_on_stays_and_says_so(self):
        ad = words("ad")
        self.jobs(("https://a.example/1", "acme", "SDET", "Brazil", ad, {}),
                  ("https://a.example/2", "acme", "SDET", "Brazil", ad, {}),
                  ("https://a.example/3", "acme", "SDET", "Brazil", ad + " now in all of LATAM", {}),
                  ("https://a.example/4", "acme", "SDET", "Brazil", words("other"), {}),
                  ("https://a.example/5", "other", "SDET", "Brazil", ad, {}))
        marks.set_fields("https://a.example/1", state="wont")
        rows = [self.rows()[f"https://a.example/{i}"] for i in range(1, 6)]
        self.assertEqual([r["state"] for r in rows], ["wont", "wont", "", "", ""])
        self.assertEqual([bool(r.get("passed_on")) for r in rows], [False, False, True, True, False])
        page = report.render(report.load(dashboard=True), "2026-12-31", report.MAIN)
        self.assertEqual(page.count("You said no to a similar opening"), 2)


class UndoTests(HolesCase):
    A, B = "https://a.example/1", "https://a.example/2"

    def setUp(self):
        super().setUp()
        self.write_board({self.A: listing(), self.B: listing()})

    def click(self, url, state, key, was="", again=False):
        serve.mark_with_undo(url, key, again=again, state=state, context=dict(
            company="circle", title="Senior Quality Engineer", state=was, urls=[self.A, self.B]))

    def states(self):
        return [marks.load().get(u, {}).get("state") for u in (self.A, self.B)]

    def test_undo_gives_back_exactly_what_the_click_changed(self):
        for first, clicked, state, was in (
                ({self.A: "wont"}, self.B, "wont", ""), ({self.A: "wont"}, self.A, "", "wont"),
                ({self.A: "applied"}, self.A, "", "applied"), ({self.B: "luna_filtered"}, self.A, "wont", ""),
                ({self.A: "luna_filtered"}, self.A, "", "luna_filtered"), ({}, self.A, "applied", "")):
            with self.subTest(first=first, clicked=clicked, state=state):
                marks.F.unlink(missing_ok=True)
                for url, value in first.items():
                    marks.set_fields(url, state=value, note="mine", row=listing())
                before = {u: dict(m, at=0) for u, m in marks.load().items()}
                self.click(clicked, state, repr((first, clicked, state)), was)
                self.assertNotEqual({u: dict(m, at=0) for u, m in marks.load().items()}, before)
                for _ in range(2):
                    serve.undo_mark(repr((first, clicked, state)))
                after = {u: dict(m, at=0) for u, m in marks.load().items() if any(m[k] for k in ("state", "note"))}
                self.assertEqual(after, before)

    def test_undo_leaves_a_newer_decision(self):
        self.click(self.A, "wont", "k3")
        time.sleep(0.002)
        marks.set_fields(self.B, state="applied", row=listing())
        serve.undo_mark("k3")
        self.assertEqual(self.states(), ["", "applied"])

    def test_undo_after_a_click_that_was_sent_twice(self):
        real, calls = marks.set_fields, []

        def half(url, **fields):
            calls.append(url)
            if len(calls) == 2:
                raise OSError("disk")
            return real(url, **fields)

        with mock.patch.object(marks, "set_fields", half), self.assertRaises(OSError):
            self.click(self.A, "wont", "k4")
        self.click(self.A, "wont", "k4")
        self.click(self.A, "wont", "k4")
        self.assertEqual(self.states(), ["wont", "wont"])
        serve.undo_mark("k4")
        self.assertEqual(self.states(), ["", ""])

    def test_undo_of_a_reopen_on_a_link_with_no_mark_of_its_own(self):
        for state in ("applied", "wont"):
            marks.F.unlink(missing_ok=True)
            marks.set_fields(self.A, state=state, row=listing())
            self.click(self.B, "", "reopen " + state, was=state)
            self.assertEqual(self.states()[0], "")
            serve.undo_mark("reopen " + state)
            self.assertEqual(self.states()[0], state)

    def test_a_click_sent_again_after_a_restart_cannot_be_undone(self):
        self.click(self.A, "wont", "k5")
        serve._undo.clear()
        time.sleep(0.002)
        self.click(self.A, "wont", "k5", again=True)
        with self.assertRaisesRegex(ValueError, "too old"):
            serve.undo_mark("k5")
        self.assertEqual(self.states(), ["wont", "wont"])

    def test_a_click_that_first_arrives_after_a_restart_can_be_undone(self):
        self.click(self.A, "wont", "k8", again=True)
        serve.undo_mark("k8")
        self.assertEqual(self.states(), ["", ""])

    def test_undo_keeps_a_note_that_came_after_the_click(self):
        self.click(self.A, "wont", "k6")
        marks.set_fields(self.A, note="call them")
        serve.undo_mark("k6")
        self.assertEqual((self.states(), marks.load()[self.A]["note"]), (["", ""], "call them"))

    def test_undo_of_a_job_that_changed_again_says_so(self):
        self.click(self.A, "wont", "k7")
        time.sleep(0.002)
        marks.set_fields(self.A, state="applied", row=listing())
        with self.assertRaisesRegex(ValueError, "changed again"):
            serve.undo_mark("k7")
        self.assertEqual(self.states()[0], "applied")

    def test_a_click_from_before_a_restart_says_so(self):
        with self.assertRaisesRegex(ValueError, "too old"):
            serve.undo_mark("unknown")


class WrongReportTests(HolesCase):
    def setUp(self):
        super().setUp()
        self.patch(rule_reports, "F", self.root / "rule-reports.json")
        rule_reports.load.side_effect = lambda: (
            json.loads(rule_reports.F.read_text()) if rule_reports.F.exists() else [])

    def test_a_report_that_is_sent_again_is_saved_once(self):
        for key in ("k1", "k1", "k2"):
            rule_reports.add("https://a.example/1", "clean", note="wrong", key=key)
        self.assertEqual([i["key"] for i in rule_reports.load()], ["k1", "k2"])


if __name__ == "__main__":
    unittest.main()
