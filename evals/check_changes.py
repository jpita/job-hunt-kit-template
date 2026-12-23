"""Run once per changed scanner revision. launchd serializes invocations."""
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
ME = Path(os.environ.get("JOBKIT_ME") or ROOT / "me")
STATE = ME / "scan" / "change-checks"
SKILL = Path.home() / ".agents/skills/job-classify"


def fingerprint():
    files = [ROOT / "evals/private/qa-postings.json", ROOT / "README.md", ME / "search.py", ME / "agent.json", ME / "preferences.md",
             SKILL / "SKILL.md", SKILL / "schema.json"]
    for folder in (ROOT / "scan", ROOT / "evals", ROOT / "templates/me", SKILL / "scripts"):
        files.extend(p for p in folder.rglob("*") if p.suffix in (".py", ".sh", ".js", ".json")
                     and not {"private", "runs", "__pycache__"}.intersection(p.relative_to(folder).parts))
    digest = hashlib.sha256()
    for path in sorted(files):
        if path.is_file():
            digest.update(str(path).encode())
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def main():
    STATE.mkdir(parents=True, exist_ok=True)
    stamp = STATE / "last"
    revision = fingerprint()
    if stamp.exists() and stamp.read_text() == revision:
        return 0
    time.sleep(3)
    if fingerprint() != revision:
        return 0
    failures = []
    # Each scanner test module initializes its own search profile on import.
    # Live Chrome and CLI evals stay off unless JOBKIT_LIVE_EVALS=1.
    live = os.environ.get("JOBKIT_LIVE_EVALS") == "1"
    suites = sorted((ROOT / "scan/tests").glob("test_*.py"))
    suites += [path for path in sorted((ROOT / "evals").glob("test_*.py"))
               if live or path.name not in ("test_postings.py", "test_qa.py")]
    with (STATE / "latest.log").open("w") as log:
        print(time.ctime(), revision, file=log)
        for suite in suites:
            print(suite.name, file=log, flush=True)
            result = subprocess.run([sys.executable, "-m", "unittest", "discover",
                                     "-s", str(suite.parent), "-p", suite.name, "-v"],
                                    cwd=ROOT, stdout=log, stderr=subprocess.STDOUT)
            if result.returncode:
                failures.append(suite.name)
        print("Failed " + ", ".join(failures) if failures else "Passed", file=log)
    stamp.write_text(revision)
    return int(bool(failures))


if __name__ == "__main__":
    sys.exit(main())
