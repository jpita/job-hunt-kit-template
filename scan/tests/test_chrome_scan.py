"""Chrome bridge, Google harvest, verification and LinkedIn scan regressions."""
import atexit
import json
import os
import pathlib
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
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

import browser_reader
import chrome_bridge
import google_scan
import harvest
import linkedin_scan
import posting_url
import scan_agent_state
import verify


class ChromeBridgeTests(unittest.TestCase):
    def queue(self, directory, url):
        path = pathlib.Path(directory)
        queue = chrome_bridge.Queue(path)
        (path / "key.request").write_text(json.dumps({"id": "key", "url": url}))
        queue.current = "key"
        return path, queue

    def test_relayed_page_must_be_the_page_that_was_requested(self):
        url = "https://www.linkedin.com/jobs/view/123/"
        with tempfile.TemporaryDirectory() as directory:
            path, queue = self.queue(directory, url)
            other = dict(resolved_url="https://www.linkedin.com/jobs/view/999/",
                         page_title="Other", body="text", linkedin_relay=True)
            self.assertFalse(queue.receive(other))
            self.assertEqual(queue.current, "key")
            same = dict(other, resolved_url=url)
            self.assertTrue(queue.receive(same))
            self.assertIsNone(queue.current)
            self.assertEqual(json.loads((path / "key.response").read_text())["body"], "text")

    def test_relay_is_refused_for_other_sites(self):
        with tempfile.TemporaryDirectory() as directory:
            _, queue = self.queue(directory, "https://example.com/job/1")
            evidence = dict(resolved_url="https://example.com/job/1", body="x", linkedin_relay=True)
            self.assertFalse(queue.receive(evidence))

    def test_challenge_page_blocks_the_site(self):
        with tempfile.TemporaryDirectory() as directory:
            path, queue = self.queue(directory, "https://jobs.lever.co/example/1")
            self.assertTrue(queue.receive(dict(page_title="Just a moment...", body="", http_status=200)))
            self.assertTrue(json.loads((path / "key.response").read_text())["blocked"])
            self.assertIn("lever.co", queue.blocked)

    def test_status_reads_a_json_404(self):
        self.assertEqual(chrome_bridge.status({"body": json.dumps({"status": 404})}), 404)
        self.assertEqual(chrome_bridge.status({"http_status": 200, "body": ""}), 200)

    def test_late_relay_save_is_kept(self):
        url = "https://jobs.lever.co/example/1"
        with tempfile.TemporaryDirectory() as directory:
            path, queue = self.queue(directory, url)
            kind, _wait = queue.take()
            self.assertEqual(kind, "wait")
            self.assertEqual(queue.current, "key")
            self.assertFalse((path / "key.response").exists())
            self.assertTrue(queue.receive(dict(resolved_url=url, page_title="Role", body="text",
                                               http_status=200, links=[{"href": url, "text": "Apply"}])))
            saved = json.loads((path / "key.response").read_text())
            self.assertEqual(saved["body"], "text")
            self.assertEqual(saved["links"][0]["text"], "Apply")
            self.assertNotIn("error", saved)

    def test_discovery_snapshot_joins_from_one_array(self):
        payload = {"resolved_url": "https://www.google.com/search", "google_links": ["https://jobs.lever.co/a/1"],
                   "blocked": False}
        text = json.dumps(payload)
        parts = [text[i:i + 20] for i in range(0, len(text), 20)]
        self.assertEqual(chrome_bridge.page_parts(json.dumps(parts)), payload)

    def test_discovery_script_unwraps_google_and_keeps_reading_the_feed(self):
        self.assertIn("searchParams.get('q')", chrome_bridge.DISCOVERY_JS)
        self.assertNotIn("JOBKIT_PART", chrome_bridge.DISCOVERY_JS)
        self.assertNotIn("if (items.size) return finish();", chrome_bridge.DISCOVERY_JS)
        self.assertIn("links", chrome_bridge.PUMP_JS)
        self.assertIn("json_ld", chrome_bridge.PUMP_JS)
        self.assertIn("scrubUrl", chrome_bridge.PUMP_JS)
        self.assertIn("x.origin+x.pathname", chrome_bridge.PUMP_JS)

    def test_env_var_name(self):
        self.assertEqual(chrome_bridge.DIRECTORY, "JOBKIT_CHROME")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("JOBKIT_CHROME", None)
            self.assertFalse(chrome_bridge.enabled())


class HarvestTests(unittest.TestCase):
    def test_queries_come_from_google_queries(self):
        with mock.patch.object(config_of(harvest), "GOOGLE_QUERIES", ["alpha OR beta"]), \
             mock.patch.object(harvest, "SEARCH_ROLES", ""):
            urls = harvest.queries()
        self.assertEqual(len(urls), len(harvest.HOSTS))
        self.assertTrue(all("alpha" in u for u in urls))

    def test_roles_add_extra_host_and_salary_searches(self):
        with mock.patch.object(config_of(harvest), "GOOGLE_QUERIES", ["alpha"]), \
             mock.patch.object(harvest, "SEARCH_ROLES", "(gamma)"), \
             mock.patch.object(harvest, "SALARY_EXCLUSIONS", ""):
            urls = harvest.queries()
        self.assertEqual(len(urls), len(harvest.HOSTS) + len(harvest.EXTRA_HOSTS)
                         + len(harvest.SALARY_HOSTS))
        self.assertTrue(all(not u.endswith("%20") for u in urls))

    def test_empty_queries_stop_the_harvest(self):
        with mock.patch.object(config_of(harvest), "GOOGLE_QUERIES", []), \
             mock.patch.object(harvest, "folder_for_today", return_value=pathlib.Path(tempfile.gettempdir())):
            self.assertEqual(harvest.main(), 1)

    def test_google_page_links_become_job_urls(self):
        page = {"url": "https://www.google.com/search?q=x",
                "resolved_url": "https://www.google.com/search?q=x",
                "body": "",
                "html": '<a href="/url?q=https://jobs.lever.co/example/'
                        '00000000-0000-0000-0000-000000000000&sa=U">x</a>'
                        '<a href="https://apply.workable.com/example/j/ABC123/">y</a>'}
        found = harvest.google_jobs(page)
        self.assertIn("https://jobs.lever.co/example/00000000-0000-0000-0000-000000000000", found)
        self.assertIn("https://apply.workable.com/example/j/ABC123", [u.rstrip("/") for u in found])

    def test_chrome_links_work_when_html_is_empty(self):
        page = {"url": "https://www.google.com/search?q=x",
                "resolved_url": "https://www.google.com/search?q=x",
                "body": "", "html": "",
                "google_links": ["https://jobs.lever.co/example/00000000-0000-0000-0000-000000000000"],
                "links": [{"href": "https://apply.workable.com/example/j/ABC123/", "text": "Apply"}]}
        found = harvest.google_jobs(page)
        self.assertIn("https://jobs.lever.co/example/00000000-0000-0000-0000-000000000000", found)
        self.assertIn("https://apply.workable.com/example/j/ABC123", [u.rstrip("/") for u in found])
        listing = {"url": "https://jobs.example/list", "resolved_url": "https://jobs.example/list",
                   "html": "", "links": [{"href": "/jobs/qa-1", "text": "QA"}]}
        self.assertEqual(harvest.links(listing), [("https://jobs.example/jobs/qa-1", "QA")])

    def test_sorry_page_is_a_block(self):
        page = {"url": "u", "resolved_url": "https://www.google.com/sorry/index", "body": ""}
        with self.assertRaises(harvest.Blocked):
            harvest.google_jobs(page)


def config_of(module):
    return module.config


class PostingUrlTests(unittest.TestCase):
    def test_reader_uses_the_shared_posting_url(self):
        self.assertIs(browser_reader.posting_url, posting_url.posting_url)

    def test_encoded_query_is_split_off_the_path(self):
        url = "https://acme.recruitee.com/o/qa-engineer%3Fsource%3Dx"
        self.assertEqual(posting_url.posting_url(url), "https://acme.recruitee.com/o/qa-engineer?source=x")

    def test_a_link_to_the_application_form_opens_the_job_page(self):
        for form, job in [
                ('https://jobs.lever.co/acme/82c0eee5-2073-4529-b0d7-4bf6860db9b1/apply',
                 'https://jobs.lever.co/acme/82c0eee5-2073-4529-b0d7-4bf6860db9b1'),
                ('https://apply.workable.com/acme/j/F26A6BC676/apply/', 'https://apply.workable.com/acme/j/F26A6BC676'),
                ('https://acme.breezy.hr/p/f5076aeea7a4-test-lead/apply', 'https://acme.breezy.hr/p/f5076aeea7a4-test-lead'),
                ('https://acme.breezy.hr/p/f5076aeea7a4-test-lead/apply?source=x',
                 'https://acme.breezy.hr/p/f5076aeea7a4-test-lead?source=x')]:
            self.assertEqual(posting_url.posting_url(form), job)
            self.assertEqual(posting_url.posting_url(job), job)
        for kept in ('https://jobs.lever.co/apply', 'https://jobs.lever.co/acme/apply',
                     'https://apply.workable.com/acme/apply/', 'https://boards.example/jobs/1/apply'):
            self.assertEqual(posting_url.posting_url(kept), kept)


class LinkedInTests(unittest.TestCase):
    def test_off_by_default(self):
        with mock.patch.object(linkedin_scan, "ENABLED", False), \
             mock.patch.object(linkedin_scan, "scan") as scan:
            self.assertEqual(linkedin_scan.main(), 0)
        scan.assert_not_called()

    def test_needs_searches(self):
        with mock.patch.object(linkedin_scan, "ENABLED", True), \
             mock.patch.object(linkedin_scan, "SEARCHES", []), \
             mock.patch.object(linkedin_scan, "scan") as scan:
            self.assertEqual(linkedin_scan.main(), 1)
        scan.assert_not_called()

    def test_only_job_and_post_permalinks_are_kept(self):
        self.assertEqual(linkedin_scan.permalink("linkedin_jobs", "https://www.linkedin.com/jobs/view/title-123/"),
                         "https://www.linkedin.com/jobs/view/123/")
        self.assertIsNone(linkedin_scan.permalink("linkedin_jobs", "https://example.com/jobs/view/123/"))
        self.assertIsNone(linkedin_scan.permalink("linkedin_feed", "https://www.linkedin.com/in/someone/"))

    def test_scan_results_use_the_home_label_and_source_bucket(self):
        item = dict(company="Example", title="Role", url="https://www.linkedin.com/jobs/view/5/",
                    evidence="Remote", posted="2026-10-01")
        data = {s: dict(status="ok", items=[item] if s == "linkedin_jobs" else []) for s in linkedin_scan.SOURCES}
        with tempfile.TemporaryDirectory() as directory:
            cache = pathlib.Path(directory) / "results.json"
            with mock.patch.object(linkedin_scan, "ENABLED", True), \
                 mock.patch.object(linkedin_scan, "SEARCHES", ["https://www.linkedin.com/jobs/search/?keywords=x"]), \
                 mock.patch.object(linkedin_scan, "CACHE", cache), \
                 mock.patch.object(linkedin_scan, "scan", return_value=(data, {})), \
                 mock.patch.object(linkedin_scan.runlog, "record") as record:
                self.assertEqual(linkedin_scan.main(), 0)
            row = json.loads(cache.read_text())["rows"]["https://www.linkedin.com/jobs/view/5/"]
            self.assertEqual(row["bucket"], "linkedin_jobs")
            self.assertTrue(row["home"])
            self.assertTrue(record.call_args.kwargs["ok"])


class GoogleProcessingTests(unittest.TestCase):
    def run_main(self, root, seen, harvest_file, fetch, read_page=None):
        patches = [
            mock.patch.object(google_scan, "SEEN", seen),
            mock.patch.object(scan_agent_state, "F", root / "agent-pending.json"),
            mock.patch.object(google_scan, "OUT", root / "report.html"),
            mock.patch.object(google_scan, "FETCH", {"lever": fetch}),
            mock.patch.object(google_scan, "render", return_value="report"),
            mock.patch.object(google_scan.bodies, "load", return_value={}),
            mock.patch.object(google_scan.bodies, "save"),
            mock.patch.object(google_scan.sys, "argv", ["google_scan.py", str(harvest_file)]),
        ]
        if read_page:
            patches.append(mock.patch.object(google_scan, "read_page", return_value=read_page))
        with mock.patch.object(google_scan.runlog, "record") as record:
            for patch in patches:
                patch.start()
            try:
                code = google_scan.main()
            finally:
                mock.patch.stopall()
        return code, record

    def test_fetch_page_uses_chrome_fixture_before_unsigned_http(self):
        url = "https://jobs.lever.co/example/00000000-0000-0000-0000-000000000000"
        markup = ('<title>Role</title><script type="application/ld+json">'
                  '{"@type":"JobPosting","title":"Role","description":"Build tools."}</script>')
        with tempfile.TemporaryDirectory() as directory:
            fixture = pathlib.Path(directory) / "pages.json"
            fixture.write_text(json.dumps({url: {"status": 200, "body": markup}}))
            with mock.patch.dict(os.environ, {"JOBKIT_PAGE_FIXTURE": str(fixture)}), \
                 mock.patch.object(google_scan, "public_page") as public:
                status, final, page = google_scan.fetch_page(url)
            public.assert_not_called()
        self.assertEqual(status, 200)
        self.assertEqual(final, url)
        self.assertIn("JobPosting", page)
        job = google_scan.from_jsonld(page, url, "example")
        self.assertEqual(job["title"], "Role")

    def test_lever_keeps_remote_hiring_evidence(self):
        with mock.patch.object(google_scan, "get", return_value={
                "text": "Engineer", "country": "CA", "workplaceType": "remote",
                "categories": {"location": "Canada"}, "descriptionPlain": "We hire anywhere."}):
            job = google_scan.fetch_lever("example", "id", "https://jobs.lever.co/example/id")
        self.assertTrue(job["remote"])

    def test_blocked_page_keeps_verified_closure_without_claiming_fresh_read(self):
        live = "https://jobs.lever.co/example/00000000-0000-0000-0000-000000000000"
        closed = "https://jobs.lever.co/example/11111111-1111-1111-1111-111111111111"
        job = dict(title="Role", loc="Exampleland", body="Test software.",
                   remote=True, country="", pay="", posted="")
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            seen = root / "google-seen.json"
            previous = dict(url=closed, title="Closed job", company="example",
                            first_seen="2026-09-20", bucket="closed", closed="2026-10-06",
                            hard=[], soft=["closure confirmed by active board"])
            seen.write_text(json.dumps([previous]))
            harvest_file = root / "harvest.json"
            harvest_file.write_text(json.dumps({"jobs": [live, closed]}))
            code, record = self.run_main(
                root, seen, harvest_file, lambda slug, jid, url: job if url == live else None,
                read_page=("unknown", "Cloudflare"))
            self.assertEqual(code, 0)
            rows = {r["url"]: r for r in json.loads(seen.read_text())}
            self.assertEqual(rows[closed], previous)
            self.assertEqual(record.call_args.kwargs["read_ok"], 1)

    def test_carried_rows_do_not_inflate_current_read_count(self):
        url = "https://jobs.lever.co/example/00000000-0000-0000-0000-000000000000"
        carried = "https://jobs.lever.co/example/11111111-1111-1111-1111-111111111111"
        job = {"title": "Role", "loc": "Exampleland", "body": "Test software.",
               "country": "", "remote": True, "pay": "", "posted": ""}
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            seen = root / "google-seen.json"
            seen.write_text(json.dumps([{"url": carried, "title": "Old job",
                                         "bucket": "clean", "first_seen": "2026-09-20"}]))
            harvest_file = root / "harvest.json"
            harvest_file.write_text(json.dumps({"jobs": [url]}))
            code, record = self.run_main(root, seen, harvest_file, lambda *a: job)
            self.assertEqual(code, 0)
            self.assertEqual(record.call_args.kwargs["read_ok"], 1)
            self.assertEqual(record.call_args.kwargs["carried"], 1)


class VerificationOrderTests(unittest.TestCase):
    class Worker:
        def __init__(self, *_arguments, **_options):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def request(self, value):
            return "live", value["url"], None

    def rows(self, count):
        return [dict(url=f"https://jobs.example/{n}", company="example", title="Role") for n in range(count)]

    def test_unchecked_rows_come_first_and_a_timed_out_row_waits_its_turn(self):
        a, b, c, d = self.rows(4)
        saved = {a["url"]: {"status": "live", "date": "2026-12-22"},
                 b["url"]: {"status": "live", "date": "2026-12-17"},
                 d["url"]: {"status": "unknown", "date": "2026-12-23",
                            "reason": "link check timed out after 120 seconds"}}
        self.assertEqual(verify.oldest_first([a, b, c, d], saved), [c, b, a, d])
        self.assertEqual(verify.oldest_first([a, b, c, d], {}), [a, b, c, d])

    ROW = dict(url="https://boards.greenhouse.io/example/jobs/1234567", company="example", title="Role")

    def check(self, state):
        with mock.patch.dict(verify.g.FETCH, {"greenhouse": lambda *_: {"title": "Role"}}), \
             mock.patch.object(verify.g, "page_state", return_value=state):
            return verify.check(dict(self.ROW))

    def test_a_page_that_chrome_did_not_read_is_not_a_broken_link(self):
        with self.assertRaises(verify.Unread) as raised:
            self.check((0, self.ROW["url"], "", "Chrome returned no result for this page"))
        self.assertEqual(str(raised.exception), "link not checked: Chrome returned no result for this page")

    def test_a_page_that_chrome_read_and_that_is_gone_is_a_broken_link(self):
        self.assertEqual(self.check((404, self.ROW["url"], "Not found", "")), ("live", "", None))
        final = "https://job-boards.greenhouse.io/example/jobs/1234567"
        self.assertEqual(self.check((200, final, "<title>Role</title>", "")), ("live", self.ROW["url"], None))

    def test_a_job_that_the_board_shows_on_its_own_site_needs_no_chrome(self):
        jid = "0f8fad5b-d9cb-469f-a165-70867728950e"
        for src, url in (("greenhouse", "https://job-boards.greenhouse.io/example/jobs/1234567"),
                         ("lever", "https://jobs.lever.co/example/" + jid),
                         ("ashby", "https://jobs.ashbyhq.com/example/" + jid)):
            with self.subTest(src), \
                 mock.patch.dict(verify.g.FETCH, {src: lambda *_, url=url: {"title": "Role", "board_url": url}}), \
                 mock.patch.object(verify.g, "page_state", side_effect=AssertionError("Chrome must not open")):
                self.assertEqual(verify.check(dict(url=url, company="example", title="Role")), ("live", url, None))

    def test_chrome_reads_a_job_that_is_on_the_employers_site_or_not_on_the_board(self):
        for job in ({"title": "Role", "board_url": "https://careers.example/jobs/1234567?gh_jid=1234567"},
                    {"title": "Role", "board_url": ""}, None):
            with self.subTest(job), mock.patch.dict(verify.g.FETCH, {"greenhouse": lambda *_, job=job: job}), \
                 mock.patch.object(verify.g, "page_state", return_value=(200, self.ROW["url"], "Role", "")) as page:
                self.assertEqual(verify.check(dict(self.ROW)), ("live", self.ROW["url"], None))
                page.assert_called()

    def test_an_open_job_on_another_job_site_keeps_its_link(self):
        url = "https://example.breezy.hr/p/0123456789ab-qa-engineer"
        for state, link in (("live", url), ("unknown", "")):
            with self.subTest(state), mock.patch.object(verify.g, "fetch_public", return_value=None), \
                 mock.patch.object(verify, "read_page", return_value=(state, None)), \
                 mock.patch.object(verify, "closure_evidence", return_value=None):
                self.assertEqual(verify.check(dict(url=url, company="example", title="Role")), (state, link, None))

    def page_state(self, page):
        with mock.patch.object(google_scan.page_read, "read", side_effect=page if isinstance(page, Exception) else None,
                               return_value=None if isinstance(page, Exception) else page):
            return google_scan.page_state("https://jobs.example/p/1")

    def test_page_state_says_why_chrome_did_not_read_a_page(self):
        url = "https://jobs.example/p/1"
        self.assertEqual(self.page_state(google_scan.page_read.Unavailable("WRONG-PROFILE")), (0, url, "", "WRONG-PROFILE"))
        failed = {"id": "k", "url": url, "error": "Chrome blocked part of the page result"}
        self.assertEqual(self.page_state(failed)[3], "Chrome blocked part of the page result")
        blocked = {"url": url, "blocked": True, "http_status": 403, "resolved_url": url, "error": "The site blocked Chrome"}
        self.assertEqual(self.page_state(blocked)[3], "The site blocked Chrome")
        gone = {"url": url, "resolved_url": url, "http_status": 404, "body": ""}
        self.assertEqual(self.page_state(gone), (404, url, "", ""))
        good = {"url": url, "resolved_url": url, "http_status": 200, "page_title": "Role", "body": "text"}
        self.assertEqual(self.page_state(good)[3], "")
        self.assertEqual(google_scan.fetch_page.__doc__ and len(self.page_state(good)), 4)

    def test_a_board_record_that_was_not_read_fails_only_its_own_page(self):
        page = {"resolved_url": "https://boards.greenhouse.io/example/jobs/1", "page_title": "Role at Example"}
        record = json.dumps({"id": 1, "title": "Role", "content": "x" * 700})
        for api in ({"id": "k", "url": "u", "error": "Chrome returned no result for this page"},
                    {"http_status": 200, "body": record[:40], "truncated": True},
                    {"http_status": 200, "body": record[:40]},
                    {"http_status": 200, "body": "[]"}, {"http_status": 200}):
            with self.assertRaises(browser_reader.UnreadPage, msg=api):
                browser_reader.greenhouse_description(page, api)
        full = browser_reader.greenhouse_description(page, {"http_status": 200, "body": record, "resolved_url": "api"})
        self.assertIn("x" * 700, full["body"])

    def embedded(self, api, frame={'board': 'example', 'token': ''}, link='https://www.example.com/careers/job/?gh_jid=77',
                 body='Careers at Example. Find your place here.', shown='', **row):
        outer = {'resolved_url': shown or link.split('?')[0], 'page_title': 'Job Listing', 'http_status': 200,
                 'body': body, 'greenhouse_embed': frame}
        asked = []
        def read(url):
            asked.append(url)
            return outer if url == link else api
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(browser_reader, 'read_url', side_effect=read):
            page = browser_reader.DesktopChrome(pathlib.Path(folder)).read({'url': link, 'title': 'QA Engineer', **row}, 0)
        return page, asked

    def test_a_company_page_with_a_greenhouse_frame_takes_the_job_text_from_the_board_record(self):
        record = json.dumps({'id': 77, 'title': 'QA Engineer', 'location': {'name': 'Remote, Brazil'},
                             'content': '&lt;p&gt;' + 'Test the product and report the defects. ' * 20 + '&lt;/p&gt;'})
        api = {'http_status': 200, 'body': record, 'resolved_url': 'https://boards-api.greenhouse.io/v1/boards/example/jobs/77'}
        page, asked = self.embedded(api)
        self.assertEqual(asked[1], 'https://boards-api.greenhouse.io/v1/boards/example/jobs/77')
        self.assertTrue(page['body'].startswith('QA Engineer\nRemote, Brazil\nTest the product'))
        self.assertEqual(page['description_url'], api['resolved_url'])
        page, asked = self.embedded(api, frame={'board': 'example', 'token': '77'}, link='https://www.example.com/careers/77')
        self.assertEqual(asked[1], 'https://boards-api.greenhouse.io/v1/boards/example/jobs/77')
        self.assertIn('Test the product', page['body'])

    def test_a_company_page_that_shows_only_its_menu_takes_the_job_text_from_the_board_record(self):
        record = json.dumps({'id': 77, 'title': 'QA Engineer', 'location': {'name': 'Toronto, ON, Canada'},
                             'content': 'Test the product and report the defects. ' * 20})
        api = {'http_status': 200, 'body': record, 'resolved_url': 'api'}
        for case, board in ((dict(src='greenhouse', company='exampleinc'), 'exampleinc'),
                            (dict(company='Example Inc.'), 'example'), (dict(src='google', company='?'), 'example'),
                            (dict(company='Example Inc.', shown='https://www.example.com.br/vagas/'), 'example'),
                            (dict(src='google', link='https://boards.greenhouse.io/exampleinc/jobs/77', shown='https://www.example.com/careers/job/'), 'exampleinc')):
            with self.subTest(case=case):
                page, asked = self.embedded(api, frame=None, **case)
                self.assertEqual(asked[1:], [f'https://boards-api.greenhouse.io/v1/boards/{board}/jobs/77'])
                self.assertTrue(page['body'].startswith('QA Engineer\nToronto, ON, Canada\nTest the product'))
        for case in (dict(body='Openings\nQA  Engineer\nToronto\nThe full text.'), dict(link='https://www.example.com/careers/77')):
            with self.subTest(case=case):
                page, asked = self.embedded(api, frame=None, **case)
                self.assertEqual((len(asked), 'description_url' in page), (1, False))

    def test_a_page_keeps_its_own_text_when_the_board_record_is_not_the_job(self):
        other = json.dumps({'id': 78, 'title': 'QA Engineer', 'content': 'x' * 700})
        for api in ({'http_status': 200, 'body': other, 'resolved_url': 'api'},
                    {'http_status': 404, 'body': '{"status":404,"error":"Job not found"}', 'resolved_url': 'api'},
                    {'error': 'Chrome returned no result for this page'}):
            page, asked = self.embedded(api)
            self.assertEqual((len(asked), page['body']), (2, 'Careers at Example. Find your place here.'))
        for frame, link in [(None, 'https://www.example.com/careers/77'),
                            ({'board': 'example', 'token': ''}, 'https://www.example.com/careers/open-positions/'),
                            ({'board': '../x', 'token': '77'}, 'https://www.example.com/careers/77'),
                            ({'board': 'example', 'token': '77'}, 'https://job-boards.greenhouse.io/example/jobs/77')]:
            page, asked = self.embedded({'error': 'not asked'}, frame=frame, link=link)
            self.assertEqual(len(asked), 1, (frame, link))

    def test_the_page_script_reports_the_greenhouse_frame_of_a_page(self):
        script = chrome_bridge.PUMP_JS
        for part in ('greenhouse.io/embed/job_app', 'greenhouse.io/embed/job_board/js', "searchParams.get('for')",
                     'ashby_null,greenhouse_embed}'):
            self.assertIn(part, script)

    def test_the_harvest_says_when_chrome_cut_the_links_of_a_page(self):
        page = {"resolved_url": "https://careers.example/", "truncated": True, "links_total": 300,
                "links": [{"href": "/job/1", "text": "Role"}]}
        import contextlib, io
        said = io.StringIO()
        with contextlib.redirect_stdout(said):
            self.assertEqual(harvest.links(page), [("https://careers.example/job/1", "Role")])
        self.assertIn("1 of 300 links kept: https://careers.example/", said.getvalue())

    def checked(self, stop_at):
        with mock.patch.object(verify, "LinkWorker", self.Worker), \
             mock.patch.object(verify.chrome_bridge, "ensure_pages"):
            return [row["url"] for row, _ in verify.check_rows(self.rows(10), stop_at)]

    def test_the_link_check_stops_when_the_chrome_session_is_gone(self):
        failing = set()
        answered, all_live = set(), threading.Event()

        class Worker(self.Worker):
            def request(_self, value):
                if value["url"] in failing:
                    # On a busy computer, a live row could answer after many failing ones.
                    all_live.wait(5)
                    raise OSError("link not checked: " + verify.chrome_bridge.NO_CALLS)
                answered.add(value["url"])
                if len(answered) == 10:
                    all_live.set()
                return "live", value["url"], None

        def checked():
            with mock.patch.object(verify, "LinkWorker", Worker), \
                 mock.patch.object(verify.chrome_bridge, "ensure_pages"):
                return list(verify.check_rows(self.rows(60), None))

        failing.update(row["url"] for row in self.rows(60)[10:])
        results = checked()
        self.assertEqual(sum(result[0] == "live" for _, result in results), 10)
        # A live row that answers late starts the count again once.
        self.assertLessEqual(len(results), 10 + 2 * verify.CHROME_GONE_ROWS + 4)
        self.assertLess(len(results), 60)
        failing.clear()
        failing.update(row["url"] for row in self.rows(60)[10:20])
        self.assertEqual(len(checked()), 60)

    def test_rows_that_need_no_chrome_do_not_hide_a_session_that_is_gone(self):
        for used_chrome, all_rows in ((False, False), (True, True)):
            class Worker(self.Worker):
                def request(_self, value):
                    if int(value["url"].rpartition("/")[2]) % 2:
                        raise OSError("link not checked: " + verify.chrome_bridge.NO_LOGIN)
                    return "live", value["url"], None, used_chrome

            with self.subTest(used_chrome), mock.patch.object(verify, "LinkWorker", Worker), \
                 mock.patch.object(verify.chrome_bridge, "ensure_pages"):
                self.assertEqual(len(list(verify.check_rows(self.rows(100)))) == 100, all_rows)

    def test_the_link_worker_says_if_a_row_asked_chrome_for_a_page(self):
        url = self.ROW["url"]
        for board_url, used_chrome in ((url, False), ("", True)):
            job = {"title": "Role", "board_url": board_url}
            with self.subTest(board_url), mock.patch.dict(verify.g.FETCH, {"greenhouse": lambda *_, job=job: job}), \
                 mock.patch.object(google_scan.page_read.chrome_bridge, "ensure_pages"), \
                 mock.patch.object(google_scan.page_read.chrome_bridge, "read",
                                   return_value=dict(resolved_url=url, http_status=200, html="Role", body="Role")):
                self.assertEqual(verify.checked(dict(self.ROW)), ["live", url, None, used_chrome])

    def test_no_new_row_starts_after_the_time_budget(self):
        self.assertEqual(len(self.checked(None)), 10)
        started = self.checked(verify.time.monotonic() - 1)
        self.assertEqual(sorted(started), [f"https://jobs.example/{n}" for n in range(4)])

    def test_the_daily_run_gives_verification_a_budget_inside_its_deadline(self):
        text = (pathlib.Path(verify.__file__).parent / "daily-agent.sh").read_text()
        self.assertIn("step 3600 verify.py --budget 3000 ", text)


if __name__ == "__main__":
    unittest.main()
