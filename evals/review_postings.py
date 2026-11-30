#!/usr/bin/env python3
"""Evaluate the scanner's posting reviewer on isolated fictional jobs."""
import argparse
from datetime import date
import json
import os
from pathlib import Path
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
SHORTLIST = {"clean", "check", "level"}


def run(provider, model, profile):
    fixture = json.loads((ROOT / "evals/examples/postings.json").read_text())
    choice = {"provider": provider, "model": model}
    os.environ["JOBKIT_ME"] = str(profile)
    sys.path.insert(0, str(ROOT / "scan"))
    search = (ROOT / "templates/me/search.py").read_text()
    search += (f'\nTARGET_LABEL = {fixture["target_role"]!r}\n'
               f'HOME_PLACES = {fixture["eligible_locations"]!r}\n')
    (profile / "search.py").write_text(search)
    (profile / "preferences.md").write_text(fixture["preferences"])

    import bodies
    import report
    import scan_agent
    import storage

    storage.write_json(scan_agent.SETTINGS, choice)
    board, cache = {}, {}
    for case in fixture["cases"]:
        url = "https://jobs.example.invalid/" + case["id"]
        board[url] = {"title": case["title"], "company": "Example Software",
                      "date": date.today().isoformat()}
        bodies.put(cache, url, case)
    storage.write_json(report.BOARD, board)
    bodies.save(cache)

    usage = []

    def invoke(choice, prompt, *, chrome=False):
        if chrome:
            # Simulate a browser returning no readable text without visiting a site.
            return json.dumps({"url": json.loads(prompt.split("URL: ", 1)[1]), "body": ""})
        return scan_agent.invoke(choice, prompt, usage=usage)

    start = time.perf_counter()
    scan_agent.review(invoke_agent=invoke)
    seconds = round(time.perf_counter() - start, 2)
    decisions = json.loads(scan_agent.REVIEWS.read_text())
    rows = []
    for case, result in zip(fixture["cases"], (decisions[url] for url in board)):
        expected = case["expected"]
        actual = result.get("bucket", "pending")
        rows.append({"id": case["id"], "expected": expected, "actual": actual,
                     "unsupported_quote": result.get("failure") == "unsupported_quote",
                     "false_exclusion": expected in SHORTLIST and actual in {"role", "country", "blocked"}})
    return {
        **choice, "cases": rows, "matches": sum(row["expected"] == row["actual"] for row in rows),
        "pending": sum(row["actual"] == "pending" for row in rows),
        "unsupported_quotes": sum(row["unsupported_quote"] for row in rows),
        "false_exclusions": sum(row["false_exclusion"] for row in rows),
        "seconds": seconds, "calls_with_usage": len(usage),
        "token_usage": {key: sum(entry.get(key, 0) for entry in usage)
                        for key in sorted({k for entry in usage for k, v in entry.items()
                                           if isinstance(v, int)})},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", required=True, choices=("claude", "codex"))
    parser.add_argument("--model", default="", help="Model ID or provider alias. Omit to use the CLI default.")
    parser.add_argument("--output", type=Path, help="Optional path for the JSON result.")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="jobkit-eval-") as directory:
        result = run(args.provider, args.model, Path(directory))
    output = json.dumps(result, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(output + "\n")
    print(output)
    return int(result["matches"] != len(result["cases"]))


if __name__ == "__main__":
    sys.exit(main())
