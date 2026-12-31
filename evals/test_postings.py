"""Run with unittest in a configured checkout. Uses the selected CLI and Chrome."""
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


@unittest.skipUnless(os.environ.get("JOBKIT_LIVE_EVALS") == "1", "live evals need JOBKIT_LIVE_EVALS=1")
@unittest.skipUnless((ME / "agent.json").exists(), "requires a configured job scanner")
class PostingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.profile = Path(tmp.name)
        self.env = dict(os.environ, JOBKIT_ME=tmp.name)
        self.env.pop("JOBKIT_CHROME", None)

    def command(self, script, *args):
        result = subprocess.run([sys.executable, script, *args], cwd=ROOT, env=self.env,
                                text=True, capture_output=True, timeout=600)
        self.assertEqual(result.returncode, 0, (result.stderr + result.stdout)[-2500:])

    def test_posting_evals(self):
        choice = json.loads((ME / "agent.json").read_text())
        output = self.profile / "scores.json"
        self.command("evals/review_postings.py", "--provider", choice["provider"],
                     "--model", choice["model"], "--output", output)
        scores = json.loads(output.read_text())
        self.assertTrue(scores["cases"])
        self.assertEqual(scores["false_exclusions"], 0)
        self.assertEqual(scores["unsupported_quotes"], 0)
        self.assertEqual(scores["calls_with_usage"], sum(
            case["expected"] != "pending" for case in scores["cases"]))

    def test_chrome_to_dashboard(self):
        self.env["JOBKIT_REVIEW_MODE"] = "agent"
        # Sample recent public postings. Only copy settings, never the decision cache.
        state = ME / "scan"
        reviews = json.loads((state / "review-decisions.json").read_text())
        board = json.loads((state / "board-seen.json").read_text())
        live = sorted((url for url, item in reviews.items()
                       if url.startswith("https://") and item.get("bucket") == "clean"
                       and item.get("access_status") == "live" and item.get("read_at")
                       and item.get("reader") == "Connected Chrome"
                       and not board.get(url, {}).get("closed")),
                      key=lambda url: reviews[url]["read_at"], reverse=True)
        closed = [url for url, item in board.items() if url.startswith("https://")
                  and item.get("closed") and (item.get("closure_evidence") or {}).get("quote")]
        self.assertTrue(live and closed, "Need one reviewed public match and one confirmed closure")
        match = live[0]
        removed = max(closed, key=lambda url: board[url]["closed"])
        self.assertNotEqual(match, removed)
        for name in ("agent.json", "search.py"):
            shutil.copyfile(ME / name, self.profile / name)
        temp = self.profile / "scan"
        temp.mkdir()
        snapshot = self.profile / "before.json"
        snapshot.write_text('{"version":1,"jobs":{}}')
        (temp / "board-seen.json").write_text(json.dumps({
            url: {"title": f"Unverified posting {name}", "company": f"Sample {name}", "date": date.today().isoformat()}
            for name, url in (("A", match), ("B", removed))}))
        self.command("scan/scan_agent.py", "--since", snapshot)
        summary = json.loads((self.profile / "summary.json").read_text())
        self.assertEqual(summary["reviewed"], 2)
        self.assertEqual(summary["pending"], 0)
        routes = {row["url"]: row["bucket"] for row in summary["results"]}
        self.assertIn(routes[match], ("clean", "check"), match)
        self.assertEqual(routes[removed], "closed", removed)
        evidence = [json.loads(path.read_text())["page"] for path in
                    self.profile.glob("reviews/*/browser-evidence.json")]
        self.assertEqual({p["url"] for p in evidence if p["verified_navigation"]}, {match, removed})
        self.command("scan/report.py")
        dashboard = (temp / "report.html").read_text()
        self.assertIn(html.escape(match), dashboard)
        self.assertNotIn(html.escape(removed), dashboard)
        self.assertIn(html.escape(removed), (temp / "report-rejected.html").read_text())
