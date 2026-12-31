"""Atomic writes for files read by the report while scans are running."""

import json
import os
import pathlib
import tempfile


def write_text(path, value):
    write_bytes(path, value.encode("utf-8"))


def write_bytes(path, value):
    path = pathlib.Path(path)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".jobscan-tmp-")
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(value)
        os.replace(tmp, path)
    except BaseException:
        pathlib.Path(tmp).unlink(missing_ok=True)
        raise


def write_json(path, value, **options):
    write_text(path, json.dumps(value, **options))
