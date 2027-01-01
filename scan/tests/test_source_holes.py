"""Cases where finding or reading jobs silently lost one."""
import atexit
import contextlib
import datetime
import io
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock


_test_root = tempfile.TemporaryDirectory(prefix="jobkit-tests-")
atexit.register(_test_root.cleanup)
_me = pathlib.Path(_test_root.name) / "me"
_me.mkdir()
(_me / "search.py").write_text(
    'NAME = ""\n'
    'TIMEZONE = "UTC"\n'
    'PORT = 8777\n'
    'ROLE_NOUN = "role"\n'
    'TARGET_LABEL = "target"\n'
    'HOME_LABEL = "home"\n'
    'ROLE_GATE = r".*"\n'
    'TARGET_TITLE = r".*"\n'
    'EXCLUDE_TITLES = r"(?!)"\n'
    'LOWER_LEVEL = r"(?!)"\n'
    'HOME_PLACES = r"Exampleland"\n'
    'HOME_COUNTRY_CODES = ["ZZ"]\n'
    'GOOGLE_QUERIES = []\n',
    encoding="utf-8")
os.environ["JOBKIT_ME"] = str(_me)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

os.environ.setdefault("JOB_SCAN_AGENT", "claude")

import chrome_bridge
import google_scan
import harvest
import linkedin_scan
import review_decisions
import scan
import scan_agent_state


def lever(number):
    return f"https://jobs.lever.co/example/{number:08d}-1111-1111-1111-111111111111"


JOB = dict(title="Role", loc="Exampleland", body="Test software.", remote=True,
           country="", pay="", posted="")


def saved(url, **fields):
    row = dict(url=url, company="example", title="Saved role", loc="Exampleland", pay="$1",
               bucket="clean", first_seen="2026-09-20", hard=[], soft=[], closed="")
    row.update(fields)
    return row


def scan_google(history, argument, read_link):
    """Run google_scan.main on temporary files. Return (exit code, rows, record mock, pending)."""
    with tempfile.TemporaryDirectory() as directory:
        root = pathlib.Path(directory)
        seen = root / "google-seen.json"
        seen.write_text(json.dumps(history))
        if isinstance(argument, dict):
            harvest_file = root / "harvest.json"
            harvest_file.write_text(json.dumps(argument))
            arguments = [str(harvest_file)]
        else:
            arguments = ["--all-known"]
            if argument is not None:
                extra = root / "harvest.json"
                extra.write_text(json.dumps({"jobs": argument}))
                arguments.append(str(extra))
        with mock.patch.object(google_scan, "SEEN", seen), \
             mock.patch.object(google_scan, "OUT", root / "report.html"), \
             mock.patch.object(google_scan, "render", return_value="report"), \
             mock.patch.object(scan_agent_state, "F", root / "pending.json"), \
             mock.patch.object(review_decisions, "F", root / "reviews.json"), \
             mock.patch.object(google_scan.bodies, "load", return_value={}), \
             mock.patch.object(google_scan.bodies, "save"), \
             mock.patch.object(google_scan.runlog, "record") as record, \
             mock.patch.object(google_scan.sys, "argv", ["google_scan.py", *arguments]), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = google_scan.main(read_link)
        rows = {r["url"]: r for r in json.loads(seen.read_text())}
        pending_file = root / "pending.json"
        pending = json.loads(pending_file.read_text()) if pending_file.exists() else {}
    return code, rows, record, pending


class FailedReadTests(unittest.TestCase):
    def test_a_failed_read_keeps_the_saved_row(self):
        unread = lever(3)
        linkedin = "https://www.linkedin.com/jobs/view/123/"
        history = [saved(unread), saved(linkedin)]
        jobs = {"jobs": [lever(1), lever(2), unread, linkedin]}
        code, rows, record, pending = scan_google(
            history, jobs,
            lambda request: ("unknown", "") if request[0] == unread else ("live", dict(JOB)))
        self.assertEqual(code, 0)
        for url in (unread, linkedin):
            for field in ("title", "company", "loc", "pay", "bucket"):
                self.assertEqual(rows[url][field], saved(url)[field])
            self.assertIn("read_error", rows[url])
            self.assertIn(url, pending)
        self.assertEqual(record.call_args.kwargs["read_ok"], 2)

    def test_a_proven_closure_is_checked_without_chrome(self):
        closed = lever(5)
        history = [saved(closed, bucket="closed", closed="2026-09-25",
                         closure_evidence={"posting_removed": True})]
        with mock.patch.dict(google_scan.FETCH, {"lever": lambda *args: None}), \
             mock.patch.object(google_scan, "read_page") as chrome:
            code, rows, _record, pending = scan_google(
                history, {"jobs": [closed]}, google_scan.read_posting)
        chrome.assert_not_called()
        self.assertEqual(code, 0)
        self.assertEqual(rows[closed], history[0])
        self.assertEqual(pending, {})

    def test_the_board_api_can_reopen_a_proven_closure(self):
        closed = lever(6)
        history = [saved(closed, bucket="closed", closed="2026-09-25",
                         closure_evidence={"posting_removed": True})]
        with mock.patch.dict(google_scan.FETCH, {"lever": lambda *args: dict(JOB)}):
            _code, rows, _record, _pending = scan_google(
                history, {"jobs": [closed]}, google_scan.read_posting)
        self.assertEqual(rows[closed]["closed"], "")


class FallbackTests(unittest.TestCase):
    def test_closed_rows_are_not_read_again(self):
        history = [saved(lever(1)), saved(lever(2), bucket="closed", closed="2026-09-25")]
        read = []
        scan_google(history, None,
                    lambda request: read.append(request[0]) or ("live", dict(JOB)))
        self.assertEqual(read, [lever(1)])

    def test_progress_is_saved_before_a_kill(self):
        history = [saved(lever(n)) for n in (1, 2, 3)]
        written = []

        def read_link(request):
            if request[0] == lever(3):
                raise KeyboardInterrupt
            return "live", dict(JOB)

        with mock.patch.object(google_scan, "SAVE_EVERY", 2), \
             mock.patch.object(google_scan.storage, "write_json",
                               side_effect=lambda path, value, **_: written.append((path.name, value))):
            with self.assertRaises(KeyboardInterrupt):
                scan_google(history, None, read_link)
        rows = {r["url"]: r for r in [v for n, v in written if n == "google-seen.json"][-1]}
        self.assertEqual(rows[lever(1)]["title"], "Role")
        self.assertEqual(rows[lever(3)]["title"], "Saved role")

    def test_the_time_budget_stops_reading_and_counts_what_is_left(self):
        history = [saved(lever(n)) for n in (1, 2, 3)]
        ticks = iter([0, 0, 5000, 5000])
        with mock.patch.object(google_scan.time, "monotonic", side_effect=lambda: next(ticks, 5000)):
            _code, rows, record, _pending = scan_google(
                history, None, lambda request: ("live", dict(JOB)))
        self.assertEqual(record.call_args.kwargs["left"], 2)
        self.assertEqual(rows[lever(1)]["title"], "Role")
        self.assertEqual(rows[lever(3)], history[2])

    def test_a_refresh_of_known_jobs_is_not_a_google_success(self):
        code, _rows, record, _pending = scan_google(
            [saved(lever(1))], None, lambda request: ("live", dict(JOB)))
        self.assertEqual(code, 0)
        self.assertEqual(record.call_args.args, ("google",))
        self.assertFalse(record.call_args.kwargs["ok"])
        self.assertIn("blocked", record.call_args.kwargs["why"])


def run_harvest(found, searches=3):
    """Run harvest.main over the searches. found(n) gives the links of search n."""
    with tempfile.TemporaryDirectory() as directory:
        root = pathlib.Path(directory)
        folder = root / "1700000000"
        folder.mkdir()
        read = []

        def links_of(number):
            read.append(number)
            return found(number)

        with mock.patch.object(harvest, "queries", return_value=list(range(1, searches + 1))), \
             mock.patch.object(harvest, "folder_for_today", return_value=folder), \
             mock.patch.object(harvest.config, "STATE", root), \
             mock.patch.object(harvest, "LISTINGS", []), \
             mock.patch.object(harvest.chrome_bridge, "enabled", return_value=True), \
             mock.patch.object(harvest, "read", side_effect=lambda number: number), \
             mock.patch.object(harvest, "google_jobs", side_effect=links_of), \
             mock.patch.object(harvest.runlog, "record") as record, \
             contextlib.redirect_stdout(io.StringIO()):
            code = harvest.main()
        files = [json.loads(p.read_text()) for p in root.glob("harvest-*.json")]
        checkpoints = sorted(p.name for p in folder.glob("*.json"))
    return code, files, checkpoints, record


class HarvestFailureTests(unittest.TestCase):
    def test_one_failed_search_keeps_the_others(self):
        def found(number):
            if number == 2:
                raise ValueError("no page")
            return [lever(number)]

        code, files, checkpoints, record = run_harvest(found)
        self.assertEqual(code, 4)
        self.assertEqual(files, [{"jobs": [lever(1), lever(3)], "failed_searches": [2]}])
        self.assertEqual(checkpoints, ["1.json", "3.json"])
        self.assertFalse(record.call_args.args[1])
        self.assertIn("2", record.call_args.kwargs["why"])

    def test_three_failed_searches_in_a_row_stop_the_reading(self):
        read = []

        def found(number):
            read.append(number)
            if number in (2, 3, 4):
                raise ValueError("no page")
            return [lever(number)]

        code, files, _checkpoints, record = run_harvest(found, searches=6)
        self.assertEqual(code, 4)
        self.assertEqual(read, [1, 2, 3, 4])
        self.assertEqual(files, [{"jobs": [lever(1)], "failed_searches": [2, 3, 4]}])
        self.assertIn("not read", record.call_args.kwargs["why"])

    def test_a_block_still_saves_the_links_found_before_it(self):
        def found(number):
            if number == 2:
                raise harvest.Blocked("sorry")
            return [lever(number)]

        code, files, _checkpoints, _record = run_harvest(found)
        self.assertEqual(code, 3)
        self.assertEqual(files, [{"jobs": [lever(1)]}])

    def test_a_job_that_closed_keeps_its_place_pay_and_other_link(self):
        apply = "https://apply.example/1"
        _code, rows, _record, _pending = scan_google(
            [saved(lever(1), alt_url=apply, home=True)], {"jobs": [lever(1)]}, lambda request: ("closed", ""))
        row = rows[lever(1)]
        self.assertEqual((row["bucket"], row["title"], row["loc"], row["pay"], row["alt_url"], row["home"]),
                         ("closed", "Saved role", "Exampleland", "$1", apply, True))

    def test_an_incomplete_search_is_not_a_google_success(self):
        _code, _rows, record, _pending = scan_google(
            [], {"jobs": [lever(1)], "failed_searches": [7]},
            lambda request: ("live", dict(JOB)))
        self.assertFalse(record.call_args.kwargs["ok"])
        self.assertIn("7", record.call_args.kwargs["why"])

    def test_a_listing_with_unread_cards_is_read_again_and_fails_the_run(self):
        code, saved, record = self.read_cards(unread=(2, 3, 4))
        self.assertEqual(code, 4)
        self.assertEqual(saved, {"jobs": [lever(3), lever(1)], "failed_listings": ["cards"]})
        self.assertFalse(record.call_args.args[1])
        self.assertEqual(record.call_args.kwargs["why"], "listing pages not read: cards")
        # One unread card: the listing is read again, and the run does not fail.
        code, saved, record = self.read_cards(unread=(2,))
        self.assertEqual((code, saved), (0, {"jobs": [lever(3), lever(1)]}))
        record.assert_not_called()

    def read_cards(self, unread):
        listing = "https://cards.example/jobs"
        pages = {listing: {"url": listing, "links": [{"href": f"https://cards.example/job/{n}", "text": ""}
                                                       for n in (1, 2, 3, 4)]}}

        def read(url):
            if str(url).endswith(tuple(f"/job/{n}" for n in unread)):
                raise ValueError("Chrome did not read it")
            return pages.get(url) or {"url": url, "links": [{"href": lever(1), "text": "Apply"}]}

        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            folder = root / "1700000000"
            folder.mkdir()
            with mock.patch.object(harvest, "queries", return_value=[1]), \
                 mock.patch.object(harvest, "folder_for_today", return_value=folder), \
                 mock.patch.object(harvest.config, "STATE", root), \
                 mock.patch.object(harvest, "LISTINGS", [(listing, "cards.example", r"/job/\d+", "cards")]), \
                 mock.patch.object(harvest.chrome_bridge, "enabled", return_value=True), \
                 mock.patch.object(harvest, "read", side_effect=read), \
                 mock.patch.object(harvest, "apply_url", side_effect=lambda page, _host: page["links"][0]["href"]), \
                 mock.patch.object(harvest, "google_jobs", return_value=[lever(3)]), \
                 mock.patch.object(harvest.runlog, "record") as record, \
                 contextlib.redirect_stdout(io.StringIO()):
                code = harvest.main()
            saved, = [json.loads(p.read_text()) for p in root.glob("harvest-*.json")]
            self.assertFalse((folder / "cards.json").exists())
        return code, saved, record

    def test_unread_listing_pages_are_not_a_google_success(self):
        _code, _rows, record, _pending = scan_google(
            [], {"jobs": [lever(1)], "failed_listings": ["cards"]},
            lambda request: ("live", dict(JOB)))
        self.assertFalse(record.call_args.kwargs["ok"])
        self.assertEqual(record.call_args.kwargs["why"], "listing pages not read: cards")

    def test_the_refresh_after_a_block_reads_the_saved_links_first(self):
        read = []
        scan_google([saved(lever(1))], [lever(2)],
                    lambda request: read.append(request[0]) or ("live", dict(JOB)))
        self.assertEqual(read, [lever(2), lever(1)])

    def test_the_daily_run_judges_a_partial_or_blocked_harvest(self):
        text = (pathlib.Path(harvest.__file__).parent / "daily-agent.sh").read_text()
        self.assertIn("0|4)", text)
        self.assertIn('--all-known "$STATE/harvest-$TODAY.json"', text)

    def test_a_search_with_no_link_is_not_saved_for_the_day(self):
        code, _files, checkpoints, _record = run_harvest(
            lambda number: [] if number == 2 else [lever(number)])
        self.assertEqual(code, 0)
        self.assertEqual(checkpoints, ["1.json", "3.json"])


def linkedin_job(number):
    return dict(url=f"https://www.linkedin.com/jobs/view/{number}/", title="Role",
                company="Example", evidence="Remote", posted="")


class LinkedInSearchTests(unittest.TestCase):
    def test_a_failed_search_does_not_stop_the_later_ones(self):
        def listing(url):
            if url == "first":
                raise ValueError("timed out")
            return [linkedin_job(2)]

        with mock.patch.object(linkedin_scan, "SEARCHES", ["first", "second"]), \
             mock.patch.object(linkedin_scan.chrome_bridge, "connected", contextlib.nullcontext), \
             mock.patch.object(linkedin_scan, "read_listing", side_effect=listing):
            result = linkedin_scan.read_jobs()
        self.assertEqual(result["items"], [linkedin_job(2)])
        self.assertEqual(result["status"], "timed out")


def run_linkedin(jobs, feed_status="ok", runs=()):
    """Run linkedin_scan.main on a scan result. Return (exit code, record mock)."""
    data = {"linkedin_jobs": {"status": "ok", "items": jobs},
            "linkedin_feed": {"status": feed_status, "items": []}}
    with tempfile.TemporaryDirectory() as directory:
        with mock.patch.object(linkedin_scan, "ENABLED", True), \
             mock.patch.object(linkedin_scan, "SOURCES", ("linkedin_jobs", "linkedin_feed")), \
             mock.patch.object(linkedin_scan, "SEARCHES", ["search"]), \
             mock.patch.object(linkedin_scan, "CACHE", pathlib.Path(directory) / "results.json"), \
             mock.patch.object(linkedin_scan, "scan", return_value=(data, {})), \
             mock.patch.object(linkedin_scan.runlog, "load", return_value=list(runs)), \
             mock.patch.object(linkedin_scan.runlog, "record") as record, \
             contextlib.redirect_stdout(io.StringIO()):
            code = linkedin_scan.main()
    return code, record


class LinkedInResultTests(unittest.TestCase):
    def test_a_failed_feed_fails_the_run(self):
        code, record = run_linkedin([linkedin_job(1)], feed_status="LinkedIn login required")
        self.assertEqual(code, 1)
        self.assertFalse(record.call_args.kwargs["ok"])
        self.assertIn("linkedin_feed: LinkedIn login required", record.call_args.kwargs["why"])

    def test_the_run_record_is_in_english_on_one_line(self):
        words = {"unknown": "Não informada", "partial_feed": "Leitura parcial do feed",
                 "failed": "Falha na leitura", "bad_link": "Leitura parcial, link inválido"}
        with mock.patch.object(linkedin_scan, "TEXT", words):
            _code, record = run_linkedin([linkedin_job(1)], feed_status="Falha na leitura (ValueError)\n")
        self.assertEqual(record.call_args.kwargs["why"],
                         "LinkedIn incomplete. linkedin_feed: Read failed (ValueError)")

    def test_a_large_drop_in_found_jobs_fails_the_run(self):
        runs = [dict(kind="linkedin", ok=True, found=58, when=datetime.date.today().isoformat())]
        code, record = run_linkedin([linkedin_job(n) for n in (1, 2, 3)], runs=runs)
        self.assertEqual(code, 1)
        self.assertEqual(record.call_args.kwargs["found"], 3)
        self.assertIn("found 3, earlier runs found 58", record.call_args.kwargs["why"])

    def test_old_and_uncounted_runs_do_not_raise_the_drop_warning(self):
        old = (datetime.date.today() - datetime.timedelta(days=9)).isoformat()
        runs = [dict(kind="linkedin", ok=True, found=58, when=old),
                dict(kind="linkedin", ok=True, linkedin_jobs=60, when=datetime.date.today().isoformat())]
        code, record = run_linkedin([linkedin_job(1)], runs=runs)
        self.assertEqual(code, 0)
        self.assertEqual(record.call_args.kwargs["found"], 1)


class LinkedInEmptySearchTests(unittest.TestCase):
    def test_an_empty_results_page_is_reported_as_a_failed_search(self):
        self.assertIn("return snapshot({discovery_error: 'LinkedIn search returned no results'})",
                      chrome_bridge.DISCOVERY_JS)

    def test_the_job_search_reads_remote_cards_that_carry_no_link(self):
        self.assertIn("""const cards = '[componentkey^="job-card-component-ref-"]';""", chrome_bridge.DISCOVERY_JS)
        self.assertIn(r"lines.findIndex((line, n) => n > 1 && /\(remot[eoa]\)$/i.test(line))", chrome_bridge.DISCOVERY_JS)
        self.assertIn("for (const link of document.querySelector(cards) ? [] : document.querySelectorAll(links))",
                      chrome_bridge.DISCOVERY_JS)

    def test_a_search_with_no_results_fails_the_run_and_keeps_the_other_search(self):
        def listing(url):
            if url == "first":
                raise ValueError("LinkedIn search returned no results")
            return [linkedin_job(2)]

        with mock.patch.object(linkedin_scan, "SEARCHES", ["first", "second"]), \
             mock.patch.object(linkedin_scan.chrome_bridge, "connected", contextlib.nullcontext), \
             mock.patch.object(linkedin_scan, "read_listing", side_effect=listing):
            jobs = linkedin_scan.read_jobs()
        self.assertEqual(jobs["status"], "LinkedIn search returned no results")
        self.assertEqual(len(jobs["items"]), 1)


class LinkedInFeedTests(unittest.TestCase):
    def test_the_feed_stays_closed_until_it_is_turned_on(self):
        opened = []
        with tempfile.TemporaryDirectory() as directory, \
             mock.patch.object(linkedin_scan, "ENABLED", True), \
             mock.patch.object(linkedin_scan, "FEED", False), \
             mock.patch.object(linkedin_scan, "SOURCES", ("linkedin_jobs",)), \
             mock.patch.object(linkedin_scan, "SEARCHES", ["search"]), \
             mock.patch.object(linkedin_scan, "CACHE", pathlib.Path(directory) / "results.json"), \
             mock.patch.object(linkedin_scan.chrome_bridge, "connected", contextlib.nullcontext), \
             mock.patch.object(linkedin_scan, "read_listing",
                               side_effect=lambda url: opened.append(url) or [linkedin_job(1)]), \
             mock.patch.object(linkedin_scan.runlog, "load", return_value=[]), \
             mock.patch.object(linkedin_scan.runlog, "record") as record, \
             contextlib.redirect_stdout(io.StringIO()):
            code = linkedin_scan.main()
        self.assertEqual(opened, ["search"])
        self.assertEqual((code, record.call_args.kwargs["ok"]), (0, True))
        self.assertNotIn("linkedin_feed", record.call_args.kwargs)

    def test_the_feed_reader_returns_more_text_than_it_shows(self):
        self.assertIn("evidence: text.slice(0, 300), text: text.slice(0, 2500)", chrome_bridge.DISCOVERY_JS)

    def test_the_feed_reader_leaves_the_menu_of_an_ad_closed(self):
        self.assertIn("|| promoted.test(card.innerText)) continue;\n          control.scrollIntoView", chrome_bridge.DISCOVERY_JS)

    def test_the_filter_reads_the_whole_post(self):
        intro = "Our team is hiring a QA engineer. Recursos and benefits below. " * 6
        post = dict(url="https://www.linkedin.com/feed/update/urn:li:activity:1/", title=intro[:100],
                    evidence=intro[:300], text=intro + "The role is fully remote.", posted="")
        with mock.patch.object(linkedin_scan.chrome_bridge, "connected", contextlib.nullcontext), \
             mock.patch.object(linkedin_scan, "FEED", True), \
             mock.patch.object(linkedin_scan, "read_jobs", return_value={"status": "ok", "items": []}), \
             mock.patch.object(linkedin_scan, "read_feed", return_value={"status": "ok", "items": [post]}), \
             contextlib.redirect_stdout(io.StringIO()):
            data, _counts = linkedin_scan.scan()
        kept = data["linkedin_feed"]["items"]
        self.assertEqual([item["url"] for item in kept], [post["url"]])
        self.assertEqual(kept[0]["evidence"], intro[:300])
        self.assertNotIn("text", kept[0])


class BoardRotationTests(unittest.TestCase):
    def test_a_board_that_missed_its_last_slot_is_due_again(self):
        today = datetime.date(2026, 12, 23)
        entries = [f"lever:board{n}" for n in range(30)]
        due = scan.todays_slice(entries, 0)
        late, later, recent = [e for e in entries if e not in due][:3]
        read = {late: "2026-12-09", later: "2026-12-15", recent: "2026-12-16"}
        picked = scan.todays_slice(entries, 0, read=read, today=today)
        self.assertEqual(picked, due + [late, later])

    def test_a_board_that_missed_two_slots_keeps_only_its_weekly_slot(self):
        today = datetime.date(2026, 12, 23)
        entries = [f"lever:board{n}" for n in range(30)]
        due = scan.todays_slice(entries, 0)
        dead = [e for e in entries if e not in due][0]
        picked = scan.todays_slice(entries, 0, read={dead: "2026-12-08"}, today=today)
        self.assertEqual(picked, due)

    def test_no_board_starts_after_the_time_budget(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            companies = root / "companies.txt"
            companies.write_text("lever:example\n")
            board = mock.Mock(return_value=[])
            with mock.patch.object(scan, "COMPANIES", companies), \
                 mock.patch.object(scan, "SEEN", root / "board-seen.json"), \
                 mock.patch.object(scan, "BOARD_LOG", root / "boards-read.json"), \
                 mock.patch.object(scan, "SLICE_SECONDS", -1), \
                 mock.patch.dict(scan.SOURCES, {"lever": board}), \
                 mock.patch.object(scan.salary_rates, "refresh"), \
                 mock.patch.object(scan.salary_boards, "save"), \
                 mock.patch.object(scan.bodies, "load", return_value={}), \
                 mock.patch.object(scan.bodies, "save"), \
                 mock.patch.object(scan.runlog, "record"), \
                 mock.patch.object(scan.sys, "argv", ["scan.py", "--slice"]), \
                 contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                scan.main()
        board.assert_not_called()

class ClosedLinkTests(unittest.TestCase):
    def test_a_dead_link_closes_while_the_same_title_is_live(self):
        row = dict(company="example", src="lever", title="Role")
        seen = {lever(1): dict(row, last_seen="2026-12-01"),
                lever(2): dict(row, last_seen="2026-12-23")}
        closed, _reopened = scan.close_missing(seen, {("lever", "example")}, "2026-12-23")
        self.assertEqual(closed, [lever(1)])
        self.assertEqual(seen[lever(1)]["closure_evidence"]["moved_to"], lever(2))
        self.assertNotIn("closed", seen[lever(2)])


if __name__ == "__main__":
    unittest.main()
