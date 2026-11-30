"""Observed salary disclosures on the configured company boards."""
from datetime import datetime
import json
from zoneinfo import ZoneInfo

import compensation
import config
import storage

STATE = config.STATE / 'salary-boards.json'
pending = {}


def load():
    return json.loads(STATE.read_text()) if STATE.exists() else {}


def observe(board, jobs, error=''):
    now = datetime.now(ZoneInfo(config.TIMEZONE) if config.TIMEZONE else None).isoformat(timespec='seconds')
    if jobs is None:
        pending[board] = {'checked_at': now, 'ok': False, 'error': error or 'Board unavailable'}
        return
    disclosures = []
    for job in jobs:
        ranges = compensation.extract(job.get('pay', ''), job.get('body', ''), job.get('pay_ranges'))
        if ranges:
            disclosures.append({'title': job['title'], 'url': job['url'],
                                'pay': job.get('pay') or ranges[0]['evidence'],
                                'currencies': sorted({r['currency'] for r in ranges})})
    pending[board] = {'checked_at': now, 'ok': True, 'jobs': len(jobs),
                      'with_salary': len(disclosures), 'examples': disclosures[:3]}


def save():
    records = load()
    for board, value in pending.items():
        if not value['ok']:
            records[board] = {**records.get(board, {}), **value}
        else:
            records[board] = value
    storage.write_json(STATE, records, indent=1, sort_keys=True)
    pending.clear()


def board_url(board):
    source, slug = board.split(':', 1)
    return {'ashby': 'https://jobs.ashbyhq.com/',
            'greenhouse': 'https://job-boards.greenhouse.io/',
            'lever': 'https://jobs.lever.co/'}[source] + slug
