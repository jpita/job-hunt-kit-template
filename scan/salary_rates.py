"""Daily reference exchange rates used to compare advertised salaries."""
from datetime import datetime, date
import json
import urllib.request
from zoneinfo import ZoneInfo

import config
import storage

STATE = config.STATE / 'salary-rates.json'
URL = 'https://api.frankfurter.dev/v1/latest?base=USD'


def load():
    if not STATE.exists():
        return {}
    value = json.loads(STATE.read_text())
    today = datetime.now(ZoneInfo(config.TIMEZONE) if config.TIMEZONE else None).date()
    if not value.get('date') or (today - date.fromisoformat(value['date'])).days > 7:
        return {}
    return value


def refresh():
    current = load()
    today = datetime.now(ZoneInfo(config.TIMEZONE) if config.TIMEZONE else None).date().isoformat()
    if current.get('checked_at') == today:
        return
    try:
        request = urllib.request.Request(URL, headers={'User-Agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(request, timeout=15) as response:
            value = json.load(response)
        if value.get('base') != 'USD' or not value.get('rates') or not value.get('date'):
            raise ValueError('Invalid exchange-rate response')
        storage.write_json(STATE, {**value, 'checked_at': today}, indent=1)
    except (OSError, ValueError) as error:
        print('Salary conversion rates unavailable:', type(error).__name__)
