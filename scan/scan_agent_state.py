"""Pending agent checks shared by the daily runner and the report."""
import json

import config
import storage
from review_decisions import identity

READ_TRIES = 3
# Chrome opened the page and never got the posting. The report keeps the job under "Awaiting review" for you.
NO_FULL_POSTING = f"The page did not show the full posting in {READ_TRIES} reads. Open the link to check it."
F = config.STATE / "agent-check-pending.json"


def load(*, strict=False):
    if not F.exists():
        return {}
    try:
        value = json.loads(F.read_text())
        if not isinstance(value, dict) or any(not isinstance(v, dict) for v in value.values()):
            raise ValueError("Invalid pending agent-check store")
        return value
    except (OSError, ValueError):
        if strict:
            raise
        return {}


def save(pending):
    storage.write_json(F, pending, indent=1)
