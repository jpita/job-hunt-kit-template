"""Chrome bridge, Google harvest, verification and LinkedIn scan regressions."""
import atexit
import json
import os
import pathlib
import sys
import tempfile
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
        job = {"title": "Role", "loc": "Exampleland", "body": "",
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


if __name__ == "__main__":
    unittest.main()
