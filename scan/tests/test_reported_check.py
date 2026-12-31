"""Evidence boundaries for automatic resolution of disputed jobs."""
import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import scan_fixture

bodies, judge, report, checks, rule_reports, runlog, rules = scan_fixture.load(
    "bodies", "judge", "report", "reported_check", "rule_reports", "runlog", "rules")

URL = "https://jobs.lever.co/example/12345678-abcd-1234-abcd-123456789abc"


class EvidenceTests(unittest.TestCase):
    def job(self, **values):
        return {**dict(title="Senior QA Engineer", loc="Brazil", body="Test software.",
                       remote=True, country=""), **values}

    def evaluate(self, note, job, **values):
        return checks.evaluate(dict(note=note, **values), "live", job, "2026-10-06")

    def test_all_complaints_need_evidence(self):
        job = self.job(loc="India", remote=True)
        _, resolved = self.evaluate("india, not remote", job)
        self.assertFalse(resolved)
        job.update(remote=False, body="Hybrid role, days per week in the office.")
        _, resolved = self.evaluate("india, not remote", job)
        self.assertEqual(resolved, "country")

    def test_missing_remote_signal_is_not_proof(self):
        _, resolved = self.evaluate("not remote", self.job(remote=None))
        self.assertFalse(resolved)

    def test_lower_level_is_not_evidence_of_wrong_role(self):
        _, resolved = self.evaluate("not a qa role", self.job(title="QA Engineer"))
        self.assertFalse(resolved)
        _, resolved = self.evaluate("not a qa role", self.job(title="Product Manager"))
        self.assertEqual(resolved, "notqa")

    def test_unknown_words_and_wrong_named_country_remain_open(self):
        for note in ("wrong location, but please investigate", "canada"):
            _, resolved = self.evaluate(note, self.job(loc="India"))
            self.assertFalse(resolved)

    def test_explicit_expected_bucket_is_honoured(self):
        _, resolved = self.evaluate("", self.job(loc="India"), expected="country")
        self.assertEqual(resolved, "country")
        _, resolved = self.evaluate("", self.job(loc="India"), expected="clean")
        self.assertFalse(resolved)

    def test_two_distinct_dates_confirm_closure(self):
        item = dict(note="404")
        first, resolved = checks.evaluate(item, "closed", None, "2026-10-06")
        self.assertFalse(resolved)
        item["last_check"] = first
        _, resolved = checks.evaluate(item, "closed", None, "2026-10-06")
        self.assertFalse(resolved)
        _, resolved = checks.evaluate(item, "closed", None, "2026-10-07")
        self.assertEqual(resolved, "closed")
        unknown, _ = checks.evaluate(item, "unknown", None, "2026-10-07")
        item["last_check"] = unknown
        _, resolved = checks.evaluate(item, "closed", None, "2026-10-08")
        self.assertFalse(resolved)

    def test_api_failure_and_blocked_or_redirected_page_are_unknown(self):
        row = dict(url=URL, company="example")
        with mock.patch.dict(checks.g.FETCH, lever=mock.Mock(return_value=None)):
            for response in ((403, URL, "blocked"), (0, URL, ""),
                             (200, "https://example.com/careers", "careers")):
                with mock.patch.object(checks.g, "fetch_page", return_value=response):
                    self.assertEqual(checks.read(row), ("unknown", None))

    def test_live_api_outweighs_a_dead_original_link(self):
        with mock.patch.dict(checks.g.FETCH, lever=mock.Mock(return_value=self.job())), \
             mock.patch.object(checks.g, "fetch_page") as page:
            self.assertEqual(checks.read(dict(url=URL))[0], "live")
            page.assert_not_called()

    def test_working_alternate_outweighs_404(self):
        job = self.job()
        with mock.patch.dict(checks.g.FETCH, lever=mock.Mock(return_value=None)), \
             mock.patch.object(checks.g, "fetch_page", side_effect=[
                 (404, URL, ""), (200, URL + "?fixed", "job")]), \
             mock.patch.object(checks.g, "from_jsonld", return_value=job):
            self.assertEqual(checks.read(dict(url=URL, alt_url=URL + "?fixed")), ("live", job))

    def test_portuguese_software_qa_roles_are_worth_a_glance(self):
        for title in ("Analista de Testes/Qualidade – Sênior",
                      "Analista de Testes Automatizados / Sistemas Sênior",
                      "Analista de Qualidade e Automação de Software Pleno | AI Engineering"):
            with self.subTest(title=title):
                bucket, _, soft = judge.judge(self.job(title=title))
                self.assertEqual(bucket, "check")
                self.assertNotIn(rules.NOT_QA_REASON, soft)
                self.assertNotIn(rules.LEVEL_REASON, soft)
        self.assertFalse(judge.keep("Analista de Qualidade de Alimentos"))
        self.assertEqual(judge.judge(self.job(title="QA Engineer"))[0], "level")
        self.assertEqual(judge.judge(self.job(title="Analista de Testes", loc="India"))[0], "country")


class PersistenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = pathlib.Path(self.temp.name)
        self.patchers = [mock.patch.object(obj, name, root / filename) for obj, name, filename in (
            (report, "BOARD", "board.json"), (report, "GOOGLE", "google.json"),
            (rule_reports, "F", "reports.json"), (bodies, "F", "bodies.json.gz"))]
        for patch in self.patchers:
            patch.start()
        self.addCleanup(self.temp.cleanup)
        for patch in self.patchers:
            self.addCleanup(patch.stop)
        self.item = dict(url=URL, company="example", title="Product Manager",
                         note="not a qa role", open=True, date="2026-10-05")
        report.BOARD.write_text(json.dumps({URL: dict(company="example", title="Product Manager",
            blocked=[], check=[], date="2026-10-05")}))
        report.GOOGLE.write_text(json.dumps([dict(url=URL, company="example", title="Product Manager",
            hard=[], soft=[], bucket="clean", first_seen="2026-10-05")]))
        rule_reports.save([self.item])

    def test_resolution_keeps_notes_new_reports_and_both_source_verdicts(self):
        job = dict(title="Product Manager", loc="Brazil", remote=True, body="Manage products.")
        check, resolved = checks.evaluate(self.item, "live", job, "2026-10-06")
        new = {**self.item, "note": "actually check something else"}
        rule_reports.save([self.item, new])
        checks.apply_results([(self.item, "live", job, check, resolved)], "2026-10-06")
        items = rule_reports.load()
        self.assertFalse(items[0]["open"])
        self.assertEqual(items[0]["note"], "not a qa role")
        self.assertTrue(items[1]["open"])
        self.assertNotIn("last_check", items[1])
        self.assertIn(rules.NOT_QA_REASON, json.loads(report.BOARD.read_text())[URL]["check"])
        self.assertEqual(json.loads(report.GOOGLE.read_text())[0]["bucket"], "notqa")

    def test_a_check_where_most_jobs_were_not_read_fails(self):
        def run(unread, total):
            items = [dict(self.item, url=URL[:-1] + str(n)) for n in range(total)]
            rule_reports.save(items)
            job = dict(title="Senior QA Engineer", loc="Brazil", remote=True, body="Test software.")
            failing = {item["url"] for item in items[:unread]}

            def read(row):
                if row["url"] in failing:
                    raise OSError("no answer")
                return "live", job

            with mock.patch.object(checks, "read", side_effect=read), \
                 mock.patch.object(checks, "apply_results"), mock.patch("builtins.print"), \
                 mock.patch.object(checks, "ENABLED", True), mock.patch.object(checks, "HERE", report.BOARD.parent), \
                 mock.patch.object(sys, "argv", ["reported_check.py"]), \
                 mock.patch.object(runlog, "record") as record:
                return checks.main(), record.call_args.kwargs

        code, record = run(3, 4)
        self.assertEqual((code, record["ok"], record["unread"]), (1, False, 3))
        self.assertEqual(record["why"], "3 of 4 reported jobs could not be read")
        code, record = run(2, 4)
        self.assertEqual((code, record["ok"]), (0, True))
        self.assertNotIn("why", record)
        # Under 3 unread jobs, the step does not fail.
        self.assertEqual(run(2, 2)[0], 0)
        # A page that was read and proves nothing is not a failed read.
        rule_reports.save([dict(self.item, url=URL[:-1] + str(n)) for n in range(4)])
        with mock.patch.object(checks, "read", return_value=("unknown", None)), mock.patch("builtins.print"), \
             mock.patch.object(runlog, "record") as record:
            self.assertFalse(checks.run()[1])
        self.assertEqual((record.call_args.kwargs["ok"], record.call_args.kwargs["unread"]), (True, 0))

    def test_dry_run_leaves_files_untouched(self):
        paths = [report.BOARD, report.GOOGLE, rule_reports.F]
        before = [p.read_bytes() for p in paths]
        with mock.patch.object(checks, "read", return_value=("unknown", None)), \
             mock.patch.object(runlog, "record") as record:
            checks.run(dry_run=True)
            record.assert_not_called()
        self.assertEqual([p.read_bytes() for p in paths], before)
        self.assertFalse(bodies.F.exists())


if __name__ == "__main__":
    unittest.main()
