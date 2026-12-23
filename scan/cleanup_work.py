"""Prune old scan work after seven days. Preview unless --apply is given."""
import argparse
from datetime import date
import fcntl
import json
from pathlib import Path
import shutil
import time

import config
import review_decisions
import scan_agent_state


def read(path):
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def completed(folder, decisions):
    if (folder / 'failure.json').exists() or (folder / 'error.txt').exists():
        return None
    if folder.parent.name == 'reviews':
        result = read(folder / 'routing.json')
    elif (folder / 'result.json').exists():
        result = read(folder / 'result.json')
    else:
        # Older Luna reviews have no result marker. Require a matching saved decision.
        job = read(folder / 'source.json').get('job')
        if not isinstance(job, dict) or not isinstance(job.get('url'), str):
            return None
        key = review_decisions.identity(job['url'])
        saved = decisions.get(key)
        decision = read(folder / 'decision.json')
        if (saved and decision.get('bucket') and (folder / 'before.json').is_file()
                and saved.get('bucket') == decision['bucket']
                and saved.get('fingerprint') == review_decisions.fingerprint(job)):
            return key
        return None
    if result.get('status') in ('routed', 'manual_mark_preserved', 'dry_run'):
        if isinstance(result.get('url'), str):
            return review_decisions.identity(result['url'])


def cleanup(apply):
    work = config.STATE / 'work'
    cutoff = time.time() - 7 * 86400
    pending = scan_agent_state.load(strict=True)
    protected = {row.get('audit') for row in pending.values()}
    decisions = review_decisions.load()
    for pattern in ('agent-checks/*/reviews/*', 'luna-reviews/*'):
        count = size = 0
        for folder in work.glob(pattern):
            if (not folder.is_dir() or folder.resolve() != folder.absolute()
                    or folder.stat().st_mtime >= cutoff or str(folder) in protected):
                continue
            key = completed(folder, decisions)
            if not key or key in pending:
                continue
            files = [path.lstat() for path in folder.rglob('*')]
            if any(item.st_mtime >= cutoff for item in files):
                continue
            if apply:
                shutil.rmtree(folder)
            count += 1
            size += sum(item.st_blocks * 512 for item in files)
        print(f'{pattern}: {count} completed reviews, {size / 1e6:.1f} MB')
    prune_old(apply, cutoff)


def folder_size(folder):
    files = [path.lstat() for path in folder.rglob('*')] if folder.is_dir() else [folder.lstat()]
    return sum(item.st_blocks * 512 for item in files)


def prune_old(apply, cutoff):
    state = config.STATE
    work = state / 'work'
    targets = []
    for folder in state.glob('recall-*'):
        if not folder.is_dir():
            continue
        batches = [p for p in folder.iterdir() if p.is_dir() and p.name.isdigit()]
        finished = batches and all((p / 'done').exists() or p.name == '99999' for p in batches)
        if finished or folder.stat().st_mtime < cutoff:
            targets.append(folder)
    for path in state.glob('chrome-pump-*.jsonl'):
        if path.stat().st_mtime < cutoff:
            targets.append(path)
    for path in state.glob('board-seen.json.backup-*'):
        if path.stat().st_mtime < cutoff:
            targets.append(path)
    gmail = work / 'gmail-check'
    if gmail.is_dir():
        newest = max((p.stat().st_mtime for p in gmail.iterdir() if p.is_dir()), default=0)
        for folder in gmail.iterdir():
            if folder.is_dir() and folder.stat().st_mtime < cutoff and folder.stat().st_mtime < newest:
                targets.append(folder)
    checks = work / 'agent-checks'
    if checks.is_dir():
        for folder in checks.iterdir():
            if folder.is_dir() and folder.stat().st_mtime < cutoff:
                targets.append(folder)
    trash = Path.home() / '.Trash' / f'job-hunt-scan-cleanup-{date.today().isoformat()}'
    count = size = 0
    for path in targets:
        size += folder_size(path)
        count += 1
        if apply:
            trash.mkdir(parents=True, exist_ok=True)
            dest = trash / path.name
            if dest.exists():
                dest = trash / f'{path.name}-{int(time.time())}'
            shutil.move(str(path), str(dest))
    print(f'old scan work: {count} items, {size / 1e6:.1f} MB')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    with (config.STATE / '.agent-check.lock').open('a+') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        cleanup(args.apply)
