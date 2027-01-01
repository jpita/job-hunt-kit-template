"""Regressions for posting text, pending reviews, the report server and empty settings."""
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import scan_fixture

(agent, bodies, browser_reader, chrome_bridge, config, google_scan, judge, marks, notify, page_read, rank, report,
 review_decisions, rules, runlog, scan, serve, storage, verify) = scan_fixture.load(
    "scan_agent", "bodies", "browser_reader", "chrome_bridge", "config", "google_scan", "judge", "marks", "notify",
    "page_read", "rank", "report", "review_decisions", "rules", "runlog", "scan", "serve", "storage", "verify")

ROOT = pathlib.Path(__file__).resolve().parents[2]
URL = "https://jobs.lever.co/example/00000000-0000-0000-0000-00000000000"
# Greenhouse sends the HTML of a description with every tag escaped.
ESCAPED = ("&lt;p&gt;You must be located in the&amp;nbsp;&lt;strong&gt;United States&lt;/strong&gt;"
           " &amp;amp; work remotely.&lt;/p&gt;")
PLAIN = "You must be located in the United States & work remotely."


class PostingTextTests(unittest.TestCase):
    def test_every_greenhouse_reader_returns_plain_text(self):
        posting = {"title": "Senior QA Engineer", "content": ESCAPED, "location": {"name": "Remote"},
                   "absolute_url": "https://boards.greenhouse.io/example/jobs/1001"}
        with mock.patch.object(scan, "get", return_value={"jobs": [posting]}), \
             mock.patch.object(google_scan, "get", return_value=posting), \
             mock.patch.object(judge, "_get", return_value=posting):
            jobs = [scan.greenhouse("example")[0],
                    google_scan.fetch_greenhouse("example", "1001", posting["absolute_url"]),
                    judge.fetch(posting["absolute_url"])]
        for job in jobs:
            self.assertEqual(" ".join(job["body"].split()), PLAIN)
            self.assertNotIn("\xa0", job["body"])
            self.assertIn(judge.judge(job)[0], ("country", "blocked"))

    def test_a_review_of_the_older_greenhouse_text_still_counts(self):
        job = {"title": "Senior QA Engineer", "loc": "Remote", "country": "", "remote": None}
        self.assertEqual(review_decisions.fingerprint({**job, "body": rules.strip(ESCAPED)}),
                         review_decisions.fingerprint({**job, "body": rules.strip_greenhouse(ESCAPED)}))

    def test_an_ashby_job_without_compensation_does_not_fail_the_board(self):
        with mock.patch.object(scan, "get", return_value={"jobs": [
                {"title": "Senior QA Engineer", "jobUrl": URL + "1", "compensation": None}]}):
            self.assertEqual(scan.ashby("example")[0]["pay"], "")


class LinkTests(unittest.TestCase):
    def test_the_page_script_keeps_only_the_greenhouse_job_id(self):
        suffix = re.search(r"resolved_url:scrubUrl\(location\.href\)\+(\(.+?\?\?''\)),page_title", chrome_bridge.PUMP_JS)
        self.assertIsNotNone(suffix)
        self.assertIn(r"gh_jid=\d+", suffix[1])

    def test_a_careers_page_link_is_verified_by_its_job_id(self):
        for final, works in (("https://example.com/careers?gh_jid=1234567", True),
                             ("https://example.com/careers", False)):
            with self.subTest(final=final), \
                 mock.patch.object(google_scan, "page_state", return_value=(200, final, "<title>Role</title>", "")):
                self.assertEqual(verify.link_works("https://example.com/careers?gh_jid=1234567", "1234567"), works)

    def test_a_greenhouse_frame_link_is_checked_by_the_page_that_it_opens(self):
        frame = "https://job-boards.greenhouse.io/embed/job_app"
        job = (200, frame, "<title>Job Application for Senior QA Engineer at Example</title>", "")
        for answer, link in ((job, frame + "?for=example&token=1234567"),
                             ((200, "https://job-boards.greenhouse.io/embed/job_board", "<title>Jobs at Example</title>", ""), ""),
                             ((200, frame, "<title>Jobs at Example</title>", ""), "")):
            def page_state(url, answer=answer):
                return answer if "/embed/" in url else (200, "https://example.com/careers", "<title>Careers</title>", "")
            with self.subTest(link=link), mock.patch.object(google_scan, "page_state", side_effect=page_state):
                self.assertEqual(verify.working_link(
                    "greenhouse", "example", "1234567", "https://example.com/careers?gh_jid=1234567"), link)

    def test_a_review_does_not_read_a_greenhouse_frame_link(self):
        url = "https://example.com/careers?gh_jid=1234567"
        for other, page in (("https://job-boards.greenhouse.io/embed/job_app?for=example&token=1234567", url),
                            ("https://job-boards.greenhouse.io/example/jobs/1234567",
                             "https://job-boards.greenhouse.io/example/jobs/1234567"), ("", url)):
            self.assertEqual(browser_reader.page_url({"url": url, "alt_url": other}), page)


class StateTests(unittest.TestCase):
    """Tests that read and write a scan state folder of their own."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = pathlib.Path(folder.name)
        for obj, name, path in (
                (report, "HERE", ""), (report, "BOARD", "board.json"), (report, "GOOGLE", "google.json"),
                (agent, "REVIEWS", "posting-reviews.json"), (agent, "SETTINGS", "agent.json"),
                (bodies, "F", "bodies.gz"), (marks, "F", "feedback.json"), (notify, "STATE", "notified.json"),
                (review_decisions, "F", "reviews.json"), (runlog, "F", "runs.json"), (runlog, "LOCK", ".runs.lock"),
                (config, "ME", "")):
            patch = mock.patch.object(obj, name, self.root / path)
            patch.start()
            self.addCleanup(patch.stop)

    def board(self, **rows):
        storage.write_json(report.BOARD, {URL + str(n): {
            "company": "example", "title": f"Senior QA Engineer {n}", "date": "2026-12-01", "loc": "Remote - Brazil",
            **row} for n, row in enumerate(rows.values())})

    def buckets(self):
        return {row["title"][-1]: row["bucket"] for row in report.load(dashboard=True)}


class PendingReviewTests(StateTests):
    def test_a_pending_review_keeps_an_excluded_job_out_of_the_shortlist(self):
        self.board(clean={}, country={"blocked": ["location: Berlin, Germany"]},
                   blocked={"blocked": ["US citizenship"]}, notqa={"check": [rules.NOT_QA_REASON]})
        before = self.buckets()
        self.assertEqual(before, {"0": "clean", "1": "country", "2": "blocked", "3": "notqa"})
        storage.write_json(agent.REVIEWS, {URL + str(n): {"pending": True} for n in range(4)})
        self.assertEqual(self.buckets(), {**before, "0": "check"})
        for row in report.load(dashboard=True):
            self.assertIn("Posting review pending", row["soft"])

    def test_the_notification_leaves_out_excluded_jobs(self):
        self.board(clean={}, country={"blocked": ["location: Berlin, Germany"]})
        storage.write_json(agent.REVIEWS, {URL + "0": {"pending": True}, URL + "1": {"pending": True}})
        with mock.patch.object(sys, "argv", ["notify.py"]), mock.patch("builtins.print"), \
             mock.patch.object(notify, "notify", return_value=True) as sent:
            notify.main()
        self.assertIn("Senior QA Engineer 0", str(sent.call_args))
        self.assertNotIn("Senior QA Engineer 1", str(sent.call_args))


class ReviewLimitTests(StateTests):
    def setUp(self):
        super().setUp()
        self.board(first={}, second={})
        storage.write_json(agent.SETTINGS, {"provider": "claude", "model": "example-model"})
        (self.root / "preferences.md").write_text("Remote only.")
        cache = {}
        for n in range(2):
            bodies.put(cache, URL + str(n), {"title": f"Senior QA Engineer {n}", "body": "Remote from Brazil."})
        bodies.save(cache)
        self.calls = []

    def run_review(self, limited, installed=True):
        def invoke(choice, _prompt):
            self.calls.append(choice["provider"])
            if choice["provider"] in limited:
                raise subprocess.CalledProcessError(1, choice["provider"], "", "ERROR: You've hit your usage limit.")
            return json.dumps({"bucket": "clean", "reason": "Fits", "quote": "Remote from Brazil."})

        # The reviewer imports these two when it runs.
        with mock.patch.dict(sys.modules, report=report, page_read=page_read), mock.patch("sys.stderr"), \
             mock.patch.object(agent.shutil, "which", return_value="/bin/other" if installed else None):
            return agent.review_queue(lambda request: agent.fallback_posting(request, invoke))

    def test_a_limit_moves_the_rest_of_the_run_to_the_other_cli(self):
        self.assertEqual(self.run_review({"claude"}), 0)
        self.assertEqual(self.calls, ["claude", "codex", "codex"])
        self.assertEqual({item["bucket"] for item in json.loads(agent.REVIEWS.read_text()).values()}, {"clean"})
        # The reviews stand under the chosen CLI, so the next run does not repeat them.
        self.assertEqual(self.run_review(set()), 0)
        self.assertEqual(len(self.calls), 3)

    def test_two_limits_pause_the_run_and_say_why(self):
        self.assertEqual(self.run_review({"claude", "codex"}), 1)
        self.assertEqual(self.calls, ["claude", "codex"])
        last = runlog.last("review", ok_only=False)
        self.assertEqual((last["ok"], last["pending"]), (False, 2))
        self.assertIn("codex reached its usage limit", last["why"])

    def review_with_failures(self, jobs, bad):
        """Review `jobs` postings where the model gives no usable answer for the numbers in `bad`."""
        self.board(**{f"job{n}": {} for n in range(jobs)})
        cache = {}
        for n in range(jobs):
            bodies.put(cache, URL + str(n), {"title": f"Senior QA Engineer {n}", "body": "Remote from Brazil."})
        bodies.save(cache)

        def assess(request):
            if int(request["job"]["url"][len(URL):]) in bad:
                return {"error": "The model gave no usable answer."}
            return {"decision": {"bucket": "clean", "reason": "Fits"}}

        with mock.patch.dict(sys.modules, report=report, page_read=page_read), mock.patch("sys.stderr"):
            return agent.review_queue(assess), runlog.last("review", ok_only=False)

    def test_one_failed_review_waits_and_does_not_fail_the_step(self):
        code, last = self.review_with_failures(4, {1})
        self.assertEqual((code, last["ok"], last["reviewed"], last["pending"]), (0, True, 3, 1))
        self.assertEqual(last["why"], "1 job(s) awaiting review")

    def test_three_failed_reviews_that_outnumber_the_finished_ones_fail_the_step(self):
        code, last = self.review_with_failures(5, {0, 1, 2})
        self.assertEqual((code, last["ok"], last["pending"]), (1, False, 3))
        code, last = self.review_with_failures(8, {0, 1, 2})
        self.assertEqual((code, last["ok"], last["pending"]), (0, True, 3))

    def test_a_limit_without_another_cli_pauses_the_run(self):
        self.assertEqual(self.run_review({"claude"}, installed=False), 1)
        self.assertEqual(self.calls, ["claude"])

    def test_another_failure_does_not_change_the_cli(self):
        def invoke(choice, _prompt):
            raise subprocess.CalledProcessError(1, choice["provider"], "", "unknown model")
        with mock.patch.dict(sys.modules, page_read=page_read), mock.patch("sys.stderr"):
            reply = agent.fallback_posting({"job": {"body": "Tests of a rate limiter."}, "read_url": URL,
                                            "choice": {"provider": "claude", "model": ""}, "context": {}}, invoke)
        self.assertIn("Provider failed", reply["pause"])
        self.assertNotIn("limit", reply)


class MarksTests(StateTests):
    def test_a_damaged_marks_file_is_kept_when_a_new_mark_is_saved(self):
        marks.F.write_text('{"https://example.com/1": {"verdict": "good"')
        with mock.patch("builtins.print"):
            marks.set_fields("https://example.com/2", verdict="good")
        self.assertEqual(list(marks.load()), ["https://example.com/2"])
        kept, = self.root.glob("feedback-damaged-*.json")
        self.assertIn("https://example.com/1", kept.read_text())


class RankTests(unittest.TestCase):
    def test_the_newer_of_two_equal_jobs_comes_first(self):
        rows = [{"title": "Role", "company": "a", "first_seen": day} for day in ("", "2026-01-01", "2026-12-01")]
        self.assertEqual([row["first_seen"] for row in sorted(rows, key=rank.sort_key)],
                         ["2026-12-01", "2026-01-01", ""])


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), serve.Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def post(self, **headers):
        port = self.server.server_port
        connection = HTTPConnection("127.0.0.1", port, timeout=10)
        self.addCleanup(connection.close)
        with mock.patch.object(serve, "set_mark") as saved, mock.patch.object(serve, "schedule_rebuild"), \
             mock.patch("builtins.print"):
            connection.request("POST", "/mark", json.dumps({"url": URL + "1", "verdict": "good"}),
                               {name: value.format(port=port) for name, value in headers.items()})
            return connection.getresponse().status, saved.called

    def test_another_website_cannot_save_a_mark(self):
        for origin in ("https://example.com", "null", "http://127.0.0.1:1", "http://localhost.example.com:{port}"):
            with self.subTest(origin=origin):
                self.assertEqual(self.post(Origin=origin), (403, False))

    def test_the_report_page_and_local_tools_can_save_a_mark(self):
        self.assertEqual(self.post(Origin="http://127.0.0.1:{port}"), (200, True))
        self.assertEqual(self.post(), (200, True))

    def test_an_extra_host_can_save_a_mark(self):
        with mock.patch.object(serve, "EXTRA_HOSTS", ("mac.example",)), \
             mock.patch.object(serve, "ALLOWED_HOSTS", ("127.0.0.1", "mac.example")):
            self.assertEqual(self.post(Host="mac.example:8777", Origin="http://mac.example:8777"), (200, True))
            self.assertEqual(self.post(Origin="https://mac.example"), (200, True))


class ServerCodeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)

    def restart(self, text, age, argv=None):
        """Check for new code where one loaded file has `text`, saved `age` seconds ago."""
        file = self.root / "rules.py"
        file.write_text(text)
        saved = file.stat().st_mtime_ns
        with mock.patch.object(serve, "loaded_code", return_value=[file, self.root / "gone.py"]), \
             mock.patch.object(serve, "STARTED", saved - 1), \
             mock.patch.object(serve.sys, "argv", ["/kit/scan/serve.py", "--port", "8777"]), \
             mock.patch.object(serve.sys, "orig_argv", argv, create=True), \
             mock.patch.object(serve.os, "execv") as start, mock.patch("builtins.print") as said:
            result = serve.restart_on_new_code(now=saved + age * 10**9)
            with mock.patch.object(serve, "STARTED", saved):
                self.assertFalse(serve.restart_on_new_code(now=saved + age * 10**9))
        return result, start, said

    def test_the_server_starts_again_when_its_code_changed(self):
        command = ["/kit/scan/serve.py", "--port", "8777"]
        # Python 3.9 has no sys.orig_argv. Later versions keep the options of Python itself in it.
        for argv, expected in ((None, command), (["python3", "-B", *command], ["-B", *command])):
            with self.subTest(argv=argv):
                result, start, said = self.restart("VALUE = 1\n", age=10, argv=argv)
                self.assertTrue(result)
                program, args = start.call_args.args
                self.assertEqual(program, sys.executable)
                self.assertEqual(args, [sys.executable, *expected, "--no-open"])
                self.assertIn("rules.py", said.call_args.args[0])

    def test_a_file_that_is_still_written_or_does_not_compile_starts_nothing(self):
        result, start, _said = self.restart("VALUE = 1\n", age=1)
        self.assertFalse(result)
        start.assert_not_called()
        serve._code_refused.clear()
        result, start, said = self.restart("def broken(:\n", age=10)
        self.assertFalse(result)
        start.assert_not_called()
        self.assertIn("does not compile", said.call_args.args[0])

    def test_the_watched_code_is_what_the_process_imported(self):
        # The test profile takes these modules out of sys.modules. The server process has them there.
        with mock.patch.dict(sys.modules, serve=serve, report=report, rules=rules, judge=judge, runlog=runlog):
            files = serve.loaded_code()
            self.assertEqual(serve.changed_code(), [])
        names = {file.name for file in files}
        self.assertLessEqual({"serve.py", "report.py", "rules.py", "judge.py", "runlog.py", "search.py"}, names)
        self.assertEqual({file.parent for file in files if file.name != "search.py"}, {serve.CODE})

    def rebuild(self, during):
        """Build the page where `during` runs in place of the report build. Return the calls for one more build."""
        state = self.root
        for name in ("report.html", "board-seen.json"):
            (state / name).write_text("{}")

        class Now:
            def __init__(self, target, daemon):
                self.start = target

        with mock.patch.object(serve, "WATCH", [state / "board-seen.json", state / "runs.json"]), \
             mock.patch.object(serve, "HERE", state), mock.patch.object(serve, "PAGE", state / "report.html"), \
             mock.patch.object(serve, "ASIDE", state / "aside.html"), \
             mock.patch.object(serve, "SALARY", state / "salary.html"), \
             mock.patch.object(serve.runlog, "F", state / "runs.json"), \
             mock.patch.object(serve.runlog, "LOCK", state / ".runs.lock"), \
             mock.patch.object(serve.threading, "Thread", Now), \
             mock.patch.object(serve, "build_report", side_effect=during), \
             mock.patch.object(serve, "schedule_rebuild") as again:
            serve.build_if_stale(force=True)
            self.assertFalse(serve._build_lock.locked())
        return again

    def test_the_report_is_built_in_another_process(self):
        with mock.patch.object(serve.subprocess, "run") as run, \
             mock.patch.object(serve.report, "main", side_effect=AssertionError("must not block the server")):
            serve.build_report()
        run.assert_called_once_with([sys.executable, str(serve.CODE / "report.py")], check=True)

    def test_an_input_saved_during_a_build_starts_one_more_build(self):
        def new_time(file):
            later = file.stat().st_mtime_ns + 5 * 10**9
            os.utime(file, ns=(later, later))

        self.rebuild(lambda: new_time(self.root / "board-seen.json")).assert_called_once_with()
        self.rebuild(lambda: serve.runlog.record("boards", True)).assert_called_once_with()
        # The build records its own run. That record alone starts no build.
        self.rebuild(lambda: serve.runlog.record("report", True)).assert_not_called()
        self.rebuild(lambda: None).assert_not_called()

    def test_a_closed_browser_connection_is_one_log_line(self):
        server = serve.Server(("127.0.0.1", 0), serve.Handler)
        self.addCleanup(server.server_close)

        def logged(error):
            with mock.patch.object(sys, "stderr", new_callable=__import__("io").StringIO) as log:
                try:
                    raise error
                except Exception:
                    server.handle_error(None, ("127.0.0.1", 50000))
                return log.getvalue()

        for error in (BrokenPipeError(32, "Broken pipe"), ConnectionResetError(54, "Connection reset by peer")):
            text = logged(error)
            self.assertEqual(len(text.splitlines()), 1)
            self.assertIn(type(error).__name__, text)
        self.assertIn("Traceback", logged(ValueError("a defect in the server")))


class EmptySettingsTests(unittest.TestCase):
    def check(self, **values):
        """What the rules say about a plain remote job and a foreign one under these settings."""
        with tempfile.TemporaryDirectory() as folder:
            me = pathlib.Path(folder)
            settings = (ROOT / "templates/me/search.py").read_text()
            (me / "search.py").write_text(settings + "".join(f"\n{k} = {v!r}" for k, v in values.items()))
            code = ("import json, judge\n"
                    "job = dict(title='Senior QA Engineer', body='', country='', remote=True)\n"
                    "print(json.dumps([judge.judge(dict(job, loc=loc), use_reviews=False)[0]"
                    " for loc in ('Remote - Worldwide', 'Remote - Germany')]))")
            result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True,
                                    env={**os.environ, "JOBKIT_ME": folder, "PYTHONPATH": str(ROOT / "scan")})
        return json.loads(result.stdout)

    def test_the_template_matches_no_job(self):
        self.assertEqual(self.check(), ["notqa", "notqa"])

    def test_empty_exclusions_and_places_match_nothing(self):
        self.assertEqual(self.check(ROLE_GATE="qa", TARGET_TITLE="senior"), ["clean", "country"])


if __name__ == "__main__":
    unittest.main()
