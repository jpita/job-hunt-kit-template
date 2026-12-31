"""Run the installed reviewer on saved posting pages and count the right sections. Makes model calls.

  JOB_SCAN_AGENT=codex python3 evals/review_locations.py --runs 3 --output evals/runs/luna.json
  JOB_SCAN_AGENT=claude JOB_SCAN_CLAUDE_MODEL=sonnet python3 evals/review_locations.py --runs 3 --output evals/runs/sonnet.json

It uses your own me/search.py and reviewer skill, and changes nothing in me/. JOB_SCAN_EFFORT sets the effort.
--pages takes another file of the same shape: [{id, url, title, page, expected, role}]. role "no" is a job that is
not your kind of work: any excluded section is right for it, and a place section on the list is wrong.
"""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scan"))
import places
import rules
import scan_agent

EXCLUDED = {"country", "notqa", "onsite", "blocked"}
RIGHT = {"wrong place": EXCLUDED, "valid": {"valid"}, "other market": {"other_market", "country", "blocked"},
         "unclear": {"unclear"}}


def section(case, value, job):
    if value["bucket"] in EXCLUDED:
        return value["bucket"]
    if value["location_eligible"] == "unclear":
        return "other_market" if rules.advertised_elsewhere(job["loc"], job["title"], job["body"]) else "unclear"
    return "valid"


def review(case, folder, shared, place_rules):
    folder.mkdir(parents=True)
    job = dict(url=case["url"], company=case.get("company", ""), title=case["title"], loc="", body=case["page"])
    if place_rules:
        job["loc"] = places.find(job)
    source = dict(input_type="evidence", access_status="live", reader="saved page", job=job)
    try:
        value = scan_agent.classify(source, folder, shared)
        if value["access_status"] == "partial":
            return dict(section="awaiting", reason=value["reason"], usage=value.get("usage"), seconds=value["seconds"])
        conflict = scan_agent.review_conflict(job, value)
        if conflict:
            value = dict(value, bucket="check", location_eligible="unclear", reason=conflict)
        model = value["bucket"]
        if place_rules:
            value = places.decide(job, value, shared)
    except (ValueError, OSError, KeyError) as error:
        return dict(section="failed", reason=str(error)[:300], usage=None, seconds=0)
    return dict(section=section(case, value, job), model_bucket=model, software_qa=value["software_qa"],
                arrangement=value["arrangement"], reason=value["reason"], usage=value.get("usage"), seconds=value["seconds"])


def correct(case, result):
    if case.get("role") == "no":
        return result["section"] in EXCLUDED
    # A software QA job in the wrong place is excluded either way. One you can take must never be called another role.
    return result["section"] in RIGHT[case["expected"]] and not (case.get("role") == "yes" and result["section"] == "notqa")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--pages", type=Path, default=ROOT / "evals/examples/location_pages.json")
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--no-place-rules", action="store_true", help="the reviewer alone, without scan/places.py")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    cases, shared = json.loads(args.pages.read_text()), scan_agent.shared_classifier()
    with tempfile.TemporaryDirectory(prefix="jobkit-locations-") as scratch, ThreadPoolExecutor(4) as pool:
        work = [(case, run, pool.submit(review, case, Path(scratch) / f"{number}-{run}", shared, not args.no_place_rules))
                for run in range(args.runs) for number, case in enumerate(cases)]
        results = [dict(id=case["id"], run=run, expected=case["expected"], **future.result()) for case, run, future in work]
    for result, (case, _run, _future) in zip(results, work):
        result["correct"] = correct(case, result)
    tokens = Counter()
    for result in results:
        usage = result["usage"] or {}
        tokens.update({name: usage[name] for name in usage if isinstance(usage[name], int)})
    summary = dict(model=scan_agent.MODEL, effort=scan_agent.EFFORT, place_rules=not args.no_place_rules,
                   right=sum(result["correct"] for result in results), total=len(results), tokens=dict(tokens),
                   seconds=round(sum(result["seconds"] or 0 for result in results), 1))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(dict(summary, results=results), ensure_ascii=False, indent=1))
    print(json.dumps(summary))
    for result in results:
        if not result["correct"]:
            print(f'{result["id"]} run {result["run"]}: expected {result["expected"]}, got {result["section"]}: {result["reason"]}')
    return int(summary["right"] != summary["total"])


if __name__ == "__main__":
    sys.exit(main())
