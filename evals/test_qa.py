"""Replay private QA regressions in Chrome using the daily scanner."""
from datetime import date
import html
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
ME = Path(os.environ.get("JOBKIT_ME") or ROOT / "me").resolve()
CASES = ROOT / "evals/private/qa-postings.json"


def replay():
    # Replace only network responses. Chrome still renders the pages and the
    # regular extraction, classification, validation and persistence all run.
    sys.path.insert(0, str(ROOT / "scan"))
    import scan_agent
    import report

    profile = Path(os.environ["JOBKIT_ME"])
    import google_scan
    pages = json.loads((profile / 'pages.json').read_text())
    from posting_url import posting_url
    for url, page in list(pages.items()):
        pages.setdefault(posting_url(url), page)
    fixture = profile / "pages.json"
    fixture.write_text(json.dumps(pages))
    os.environ["JOBKIT_PAGE_FIXTURE"] = str(fixture)
    def replay_http(url):
        page = pages.get(url, {})
        return page.get('status', 404), url, page.get('body', '')
    google_scan.public_page = replay_http
    result = scan_agent.main(["--since", str(profile / "before.json")])
    if not (profile / "summary.json").exists():
        sys.exit(result or 1)
    report.main()


@unittest.skipUnless(os.environ.get("JOBKIT_LIVE_EVALS") == "1", "live evals need JOBKIT_LIVE_EVALS=1")
@unittest.skipUnless(CASES.exists(), "private QA fixtures unavailable")
class DailyQA(unittest.TestCase):
    def test_daily_qa(self):
        cases = json.loads(CASES.read_text())
        seen = {case["url"] for case in cases}
        for fixture in sorted((ME / "scan").glob("recall-*/cases/*.json")):
            recovered = json.loads(fixture.read_text())
            if recovered["url"] not in seen:
                seen.add(recovered["url"])
                cases.append(recovered)
        for offset in range(0, len(cases), 15):
            self.replay_cases(cases[offset:offset + 15])

    def replay_cases(self, cases):
        with tempfile.TemporaryDirectory(prefix="jobkit-qa-") as tmp:
            profile = Path(tmp)
            state = profile / "scan"
            state.mkdir()
            for name in ("search.py", "agent.json"):
                shutil.copyfile(ME / name, profile / name)
            pages, board = {}, {}
            for case in cases:
                url = case["url"]
                title = html.escape(case["title"])
                page = f"<title>{title}</title>"
                if "location" in case:
                    page += f"<h1>{title}</h1><p>Location: {html.escape(case['location'])}</p>"
                page += "<article><pre>" + html.escape(case["text"]) + "</pre></article>"
                pages[url] = dict(status=case.get("status", 200),
                                  contentType="text/html; charset=utf-8", body=page)
                board[url] = dict(title=case["title"], company=url.split("/")[2],
                                  date=date.today().isoformat())
            self.assertEqual(len(pages), len(cases))
            archived = {c["url"]: {"state": "luna_filtered", "note": c["prior"]}
                        for c in cases if c.get("prior") in {"country", "notqa"}}
            (state / "feedback.json").write_text(json.dumps(archived))
            (profile / "pages.json").write_text(json.dumps(pages))
            (profile / "before.json").write_text('{"version":1,"jobs":{}}')
            (state / "board-seen.json").write_text(json.dumps(board))
            env = dict(os.environ, JOBKIT_ME=tmp)
            env.pop("JOBKIT_CHROME", None)
            run = subprocess.run([sys.executable, __file__, "--replay"], cwd=ROOT, env=env,
                                 capture_output=True, text=True, timeout=900)
            self.assertEqual(run.returncode, 0, (run.stderr + run.stdout)[-1800:])
            summary = json.loads((profile / "summary.json").read_text())
            routes = {r["url"]: r["bucket"] for r in summary["results"]}
            pending = json.loads((state / "agent-check-pending.json").read_text())
            dashboard = (state / "report.html").read_text()
            archive = (state / "report-rejected.html").read_text()
            for case in cases:
                url = case["url"]
                with self.subTest(case=case["id"], previous=case.get("prior")):
                    if "pending" in case["expected"]:
                        self.assertNotIn(url, routes)
                        self.assertEqual(pending[url]["status"], "needs_browser")
                    else:
                        self.assertIn(routes.get(url), case["expected"], pending.get(url, {}).get("reason"))
                    visible = bool(set(case["expected"]) & {"clean", "check", "level", "pending"})
                    self.assertEqual(html.escape(url) in dashboard, visible)
                    self.assertEqual(html.escape(url) in archive, not visible)
            self.assertEqual(summary["pending"], sum("pending" in c["expected"] for c in cases))
            self.assertEqual(summary["reviewed"] + summary["pending"], len(cases))
            self.assertEqual(summary["cached"], 0)
            self.assertEqual(summary["recovered"], len(archived))


if __name__ == "__main__":
    if sys.argv[1:] == ["--replay"]:
        replay()
    else:
        unittest.main()
