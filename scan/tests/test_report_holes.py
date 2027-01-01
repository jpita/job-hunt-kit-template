"""Jobs must not come back, vanish or show as healthy when they should not."""
import fcntl
import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

import scan_fixture

marks, report, serve, notify, review_decisions, rule_reports, scan_agent_state = scan_fixture.load(
    "marks", "report", "serve", "notify", "review_decisions", "rule_reports", "scan_agent_state")


def listing(**fields):
    return {**dict(company="circle", title="Senior Quality Engineer",
                   blocked=[], check=[], date="2026-10-07"), **fields}


class HolesCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        # Lazy imports inside the scanner must find the modules loaded above.
        modules = mock.patch.dict(sys.modules, {
            "config": report.config, "report": report, "bodies": report.bodies})
        modules.start()
        self.addCleanup(modules.stop)
        self.board = self.root / "board-seen.json"
        self.google = self.root / "google-seen.json"
        for obj, name, value in (
                (report, "HERE", self.root), (report, "BOARD", self.board),
                (report, "GOOGLE", self.google), (report, "LINKEDIN", False),
                (report, "HOME_REMOTE_BUCKET", ""), (marks, "F", self.root / "feedback.json"),
                (scan_agent_state, "F", self.root / "agent-check-pending.json")):
            self.patch(obj, name, value)
        self.patch(review_decisions, "load", mock.Mock(return_value={}))
        self.patch(rule_reports, "load", mock.Mock(return_value=[]))
        self.patch(report.bodies, "load", mock.Mock(return_value={}))
        self.patch(report.salary_rates, "load", mock.Mock(return_value={}))

    def patch(self, obj, name, value):
        patcher = mock.patch.object(obj, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write_board(self, data):
        self.board.write_text(json.dumps(data))


class GroupedWontTests(HolesCase):
    def setUp(self):
        super().setUp()
        self.urls = ["https://jobs.ashbyhq.com/circle/" + str(i) for i in range(3)]
        self.other = "https://jobs.ashbyhq.com/other/1"
        self.write_board({**{u: listing() for u in self.urls}, self.other: listing(company="other")})
        self.context = dict(company="circle", title="Senior Quality Engineer",
                            state="", urls=self.urls)

    def test_wont_and_reopen_reach_every_url_of_the_group(self):
        serve.set_mark(self.urls[0], context=self.context, state="wont")
        saved = marks.load()
        self.assertEqual([saved[u]["state"] for u in self.urls], ["wont"] * 3)
        self.assertNotIn(self.other, saved)
        serve.set_mark(self.urls[0], context={**self.context, "state": "wont"}, state="")
        self.assertEqual([marks.load()[u]["state"] for u in self.urls], [""] * 3)

    def test_wont_keeps_an_applied_variant(self):
        marks.set_fields(self.urls[2], row=dict(company="circle", title="Senior Quality Engineer"),
                         state="applied")
        serve.set_mark(self.urls[0], context=self.context, state="wont")
        self.assertEqual(marks.load()[self.urls[2]]["state"], "applied")
        self.assertEqual(marks.load()[self.urls[1]]["state"], "wont")

    def test_unnamed_employers_are_not_one_role(self):
        rows = [dict(company=name, title="QA Engineer", url=url)
                for name in ("Not stated", "Não informada")
                for url in ("https://a.example/1", "https://a.example/2")]
        self.assertEqual(len({report.role_identity(r) for r in rows}), 2)
        self.assertEqual(report.role_identity(rows[0]), ("https://a.example/1", ""))

class LinkSpellingTests(HolesCase):
    CLEAN = "https://jobs.smartrecruiters.com/Natixis/744-qa-engineer"

    def test_one_link_has_one_identity(self):
        for other in (self.CLEAN + "%23", self.CLEAN + "#", self.CLEAN + "?lang=es",
                      self.CLEAN + "?utm_source=x",
                      self.CLEAN.replace("Natixis", "natixis")):
            self.assertEqual(report.job_identity(other), report.job_identity(self.CLEAN), other)
        page = "https://a.example/careers/8238502003"
        for other in (page + "?gh_jid=8238502003", page + "/", "https://boards.greenhouse.io/a/jobs/8238502003"):
            self.assertEqual(report.job_identity(other), report.job_identity(page), other)
        for other in ("https://a.example/careers/8238502004", "https://a.example/careers/82385020",
                      "https://a.example/blog/8238502003", "https://www.linkedin.com/jobs/view/8238502003/"):
            self.assertNotEqual(report.job_identity(other), report.job_identity(page), other)
        self.assertNotEqual(report.job_identity("https://a.example/jobs?gh_jid=1"),
                            report.job_identity("https://a.example/jobs?gh_jid=2"))
        self.assertNotEqual(report.job_identity("https://a.example/careers#/job/1"),
                            report.job_identity("https://a.example/careers#/job/2"))

    def test_mark_covers_the_other_spelling_and_shows_it_once(self):
        dirty = self.CLEAN + "%23"
        self.write_board({self.CLEAN: listing(), dirty: listing(title="QA Engineer II")})
        marks.set_fields(self.CLEAN, state="wont")
        rows = report.load(dashboard=True)
        self.assertEqual([(r["url"], r["state"], r["bucket"]) for r in rows],
                         [(self.CLEAN, "wont", "handled")])
        self.assertEqual(rows[0]["variants"], [dirty])
        self.assertEqual({r["url"] for r in report.load()}, {self.CLEAN, dirty})

    def test_reopen_clears_the_mark_on_the_other_spelling(self):
        dirty = self.CLEAN + "%23"
        self.write_board({self.CLEAN: listing()})
        marks.set_fields(dirty, state="wont")
        serve.set_mark(self.CLEAN, state="")
        self.assertFalse(marks.is_handled(marks.load()[dirty]))

class LinkCheckAgeTests(HolesCase):
    def test_old_closed_check_holds_and_old_live_check_expires(self):
        gone, moved, untried = ("https://a.example/" + n for n in ("gone", "moved", "untried"))
        old = "2026-10-20"
        self.write_board({u: listing(title=u) for u in (gone, moved, untried)})
        (self.root / "link-checks.json").write_text(json.dumps({
            gone: {"status": "closed", "link": "", "date": old},
            moved: {"status": "live", "link": "https://a.example/new", "date": old},
            untried: {"status": "unknown", "tried": old}}))
        rows = {r["url"]: r for r in report.load()}
        self.assertEqual((rows[gone]["bucket"], rows[gone]["closed"]), ("closed", old))
        self.assertEqual(rows[moved]["alt_url"], "")
        self.assertEqual(rows[untried]["closed"], "")

class HighSalaryTests(HolesCase):
    def test_a_job_above_the_threshold_is_listed_once_in_high_salary(self):
        def row(number, title, salary):
            return dict(company="circle", title=title, url="https://a.example/" + number,
                        bucket="clean", hard=[], soft=[], first_seen="2026-12-01",
                        sources={"boards"}, loc="", pay="", state="", mark="", closed="",
                        salary=salary)

        pay = dict(annual_min=150000, annual_max=170000, currency="USD")
        rows = [row("1", "Senior QA Engineer", pay), row("2", "Senior QA Engineer", None),
                row("3", "QA Lead", None)]
        page = report.render(rows, "2026-12-23")
        high = page.split('<details class="highsalary"')[1].split("</details>")[0]
        for number in "12":
            link = f'href="https://a.example/{number}"'
            self.assertIn(link, high)
            self.assertEqual(page.count(link), 1)
        self.assertNotIn('href="https://a.example/3"', high)

class HealthCoverageTests(HolesCase):
    def setUp(self):
        super().setUp()
        self.patch(report, "LINKEDIN", True)
        self.patch(report, "REPORTED_CHECK", True)
        self.patch(report, "BOARD_LOG", self.root / "boards-read.json")
        self.patch(report.runlog, "F", self.root / "runs.json")

    def write_runs(self, *runs):
        report.runlog.F.write_text(json.dumps(
            [dict(when="2026-10-09T08:00:00+00:00", **run) for run in runs]))

    def test_every_recorded_source_is_in_the_banner_and_the_notification(self):
        kinds = ("linkedin", "discovery", "reported", "brazil_jobs")
        self.write_runs(*(dict(kind=k, ok=False, why=k + " broke") for k in kinds),
                        dict(kind="gmail", ok=False, why="old"))
        items = {i["label"]: i for i in report.health("2026-10-09")[0]}
        for label, kind in zip(("LinkedIn scan", "Board discovery", "Reported job check",
                                "Brazil jobs"), kinds):
            self.assertEqual(items[label]["state"], "bad")
            self.assertIn(kind + " broke", items[label]["note"])
        self.assertNotIn("Gmail", items)
        said = " ".join(notify.failures())
        for kind in kinds:
            self.assertIn(kind + " broke", said)

    def test_the_claude_login_is_first_and_warns_before_it_ends(self):
        gone = "Claude is not logged in. Run `claude auth login` in a terminal."
        self.write_runs(dict(kind="linkedin", ok=False, why="LinkedIn incomplete"),
                        dict(kind="login", ok=False, why=gone))
        items = report.health("2026-10-09")[0]
        self.assertEqual((items[0]["label"], items[0]["state"]), ("Claude login", "bad"))
        self.assertIn(gone, items[0]["note"])
        self.assertTrue(notify.failures()[0].startswith("Claude login: " + gone))
        self.write_runs(dict(kind="login", ok=True, why="The Claude login ends on 11 Oct 2026.", days_left=2))
        item = report.health("2026-10-09")[0][0]
        self.assertEqual((item["state"], item["note"]), ("warn", "The Claude login ends on 11 Oct 2026."))
        self.write_runs(dict(kind="login", ok=True, why="The Claude login ends on 06 Nov 2026.", days_left=28))
        self.assertEqual(report.health("2026-10-09")[0][0]["state"], "ok")

    def test_a_large_review_backlog_is_a_warning(self):
        self.write_runs(dict(kind="agent_check", ok=True, pending=400))
        item = next(i for i in report.health("2026-10-09")[0] if i["label"] == "Agent review")
        self.assertEqual((item["state"], item["note"]), ("warn", "400 job(s) awaiting review"))

class MarkLockTests(HolesCase):
    def locked(self):
        with (self.root / ".feedback.lock").open("a+") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            return False

    def test_save_holds_the_lock_and_the_report_load_does_not(self):
        seen = {}
        save = marks.save

        def saving(store):
            seen["save"] = self.locked()
            save(store)

        def finding(url):
            seen["row_for"] = self.locked()
            return dict(company="circle", title="QA Lead")

        self.patch(marks, "save", saving)
        self.patch(report, "row_for", finding)
        marks.set_fields("https://a.example/1", state="applied")
        self.assertEqual(seen, {"row_for": False, "save": True})
        self.assertEqual(marks.load()["https://a.example/1"]["application"]["title"], "QA Lead")


if __name__ == "__main__":
    unittest.main()
