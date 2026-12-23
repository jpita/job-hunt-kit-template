#!/usr/bin/env python3
"""Evaluate the scanner's posting reviewer on isolated fictional jobs."""
import argparse
from datetime import date
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
SHORTLIST = {"clean", "check", "level"}
EXTERNAL_PROVIDERS = {
    "kimi": ["kimi", "--output-format", "stream-json"],
    "deepseek": ["reasonix", "--allowed-tools", "", "--output-format", "json"],
    "grok": ["grok", "--tools", "", "--permission-mode", "dontAsk", "--output-format", "json"],
}


def run(provider, model, profile):
    fixture = json.loads((ROOT / "evals/examples/postings.json").read_text())
    choice = {"provider": provider, "model": model}
    os.environ["JOBKIT_ME"] = str(profile)
    os.environ.pop("JOBKIT_CHROME", None)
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

    # The external adapters are eval-only. The scanner validates its own provider separately.
    settings = {"provider": "codex", "model": ""} if provider in EXTERNAL_PROVIDERS else choice
    storage.write_json(scan_agent.SETTINGS, settings)
    board, cache = {}, {}
    for case in fixture["cases"]:
        url = "https://jobs.example.invalid/" + case["id"]
        board[url] = {"title": case["title"], "company": "Example Software",
                      "date": date.today().isoformat()}
        bodies.put(cache, url, case)
    storage.write_json(report.BOARD, board)
    bodies.save(cache)

    usage = []
    unconfirmed = set()

    def invoke(_settings, prompt):
        if provider not in EXTERNAL_PROVIDERS:
            return scan_agent.invoke(choice, prompt, usage=usage)
        with tempfile.TemporaryDirectory(prefix="jobkit-eval-cli-") as scratch:
            command = [*EXTERNAL_PROVIDERS[provider], *(["--model", model] if model else [])]
            env = None
            if provider == "kimi":
                command += ["--skills-dir", scratch]
            elif provider == "grok":
                command += ["--json-schema", json.dumps({
                    "type": "object",
                    "properties": {field: {"type": "string"} for field in ("bucket", "reason", "quote")},
                    "required": ["bucket", "reason", "quote"],
                    "additionalProperties": False,
                })]
            elif provider == "deepseek":
                local_home = Path(os.environ.get("REASONIX_HOME") or Path.home() / ".reasonix").expanduser().resolve()
                eval_home = Path(scratch) / "reasonix"
                eval_home.mkdir()
                for name in ("config.toml", ".env"):
                    source = local_home / name
                    if source.is_file():
                        (eval_home / name).symlink_to(source)
                env = {**os.environ, "REASONIX_HOME": str(eval_home), "REASONIX_STATE_HOME": str(eval_home)}
            result = subprocess.run([*command, "-p", prompt], cwd=scratch, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, env=env, text=True, timeout=240,
                                    check=provider != "deepseek")
        output = result.stdout
        if provider == "deepseek":
            try:
                event = json.loads(output)
            except ValueError:
                result.check_returncode()
                raise
            content = event.get("result")
            if result.returncode or event.get("is_error"):
                status = (event.get("subtype"), event.get("error_code"), event.get("display_status"))
                if "completion_uncertain" not in status or not isinstance(content, str) or not content.strip():
                    result.check_returncode()
                    raise ValueError("Reasonix reported a provider error")
                unconfirmed.add(json.loads(prompt.rsplit("\n", 1)[-1])["posting"]["url"])
            if event.get("usage"):
                usage.append(event["usage"])
            return content if isinstance(content, str) else ""
        if provider == "kimi":
            for line in reversed(output.splitlines()):
                if not line.strip():
                    continue
                event = json.loads(line)
                content = event.get("content")
                if event.get("role") == "assistant" and isinstance(content, str) and not event.get("tool_calls"):
                    return content.strip()
            return ""
        if provider == "grok":
            content = json.loads(output).get("text")
            return content if isinstance(content, str) else ""
        return output.strip()

    start = time.perf_counter()
    scan_agent.review(invoke_agent=invoke)
    seconds = round(time.perf_counter() - start, 2)
    decisions = json.loads(scan_agent.REVIEWS.read_text())
    rows = []
    for case, url in zip(fixture["cases"], board):
        result = decisions[url]
        expected = case["expected"]
        actual = result.get("bucket", "pending")
        rows.append({"id": case["id"], "expected": expected, "actual": actual,
                     "cli_completion_unconfirmed": url in unconfirmed,
                     "unsupported_quote": result.get("failure") == "unsupported_quote",
                     "false_exclusion": expected in SHORTLIST and actual in {"role", "country", "blocked"}})
    return {
        **choice, "cases": rows, "matches": sum(row["expected"] == row["actual"] for row in rows),
        "unconfirmed_completions": len(unconfirmed),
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
    parser.add_argument("--provider", required=True, choices=("claude", "codex", *EXTERNAL_PROVIDERS))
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
    return int(result["matches"] != len(result["cases"]) or bool(result["unconfirmed_completions"]))


if __name__ == "__main__":
    sys.exit(main())
