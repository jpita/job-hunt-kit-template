"""List the failed reviews of one review step, each with the page Chrome showed."""
import html
import json
from pathlib import Path

import storage

STYLE = ('body{font:15px/1.5 -apple-system,system-ui,sans-serif;max-width:1100px;margin:0 auto;padding:32px 20px}'
         'h2{font-size:17px;margin-top:40px;border-top:1px solid #8884;padding-top:20px}'
         'table{border-collapse:collapse;width:100%}th{text-align:left;width:150px;font-weight:normal;opacity:.7}'
         'th,td{padding:6px 10px;border-bottom:1px solid #8884;vertical-align:top;word-break:break-word}'
         'pre{white-space:pre-wrap;font-size:12px;max-height:360px;overflow:auto}'
         'img{max-width:100%;border:1px solid #8884;margin-top:12px}summary{cursor:pointer;margin-top:10px}')


def load(path):
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def failures(step):
    """One entry per failed review of the step folder, in the order the failures happened."""
    items = []
    files = sorted((step / 'reviews').glob('*/failure.json'), key=lambda file: file.stat().st_mtime)
    for file in files:
        folder = file.parent
        failure = load(file)
        page = load(folder / 'browser-evidence.json').get('page') or {}
        shot = load(folder / 'screenshot.json')
        results = sorted(folder.glob('attempt-*/result.json'))
        row = failure.get('row') or {}
        items.append({
            'url': failure.get('url') or row.get('url') or '',
            'title': row.get('title') or page.get('page_title') or '', 'company': row.get('company') or '',
            'status': failure.get('status') or '', 'reason': failure.get('reason') or '',
            'tries': failure.get('browser_attempts'),
            'model_reason': load(results[-1]).get('reason') or '' if results else '',
            'page_title': page.get('page_title') or '', 'http_status': page.get('http_status'),
            'resolved_url': page.get('resolved_url') or '', 'read_at': page.get('read_at') or '',
            'body': (page.get('body') or '').strip(),
            'screenshot': f"reviews/{folder.name}/{shot['file']}" if shot.get('file') else '',
            'screenshot_at': shot.get('taken_at') or '', 'screenshot_note': shot.get('error') or '',
            'screenshot_url': shot.get('resolved_url') or '',
        })
    return items


def render(items, step):
    e = html.escape
    cards = []
    for number, item in enumerate(items, 1):
        if item['screenshot']:
            picture = (f'<p><a href="{e(item["screenshot"])}"><img src="{e(item["screenshot"])}" '
                       f'alt="Screenshot of failure {number}"></a></p>')
            shown = f'Taken at {e(item["screenshot_at"])}. Address: {e(item["screenshot_url"] or "not saved")}.'
        else:
            picture = ''
            shown = 'No screenshot. ' + e(item['screenshot_note'] or 'Chrome was not asked for one.')
        saved = (f'Tab title: {e(item["page_title"] or "none")}. HTTP {item["http_status"]}. '
                 f'Final address: {e(item["resolved_url"] or "none")}. Page text: {len(item["body"])} characters. '
                 f'Read at {e(item["read_at"] or "none")}.')
        cards.append(
            f'<section id="f{number}"><h2>{number}. {e(item["title"] or "(no title saved)")} {e(item["company"])}</h2>'
            f'<table><tr><th>Job link</th><td><a href="{e(item["url"])}">{e(item["url"])}</a></td></tr>'
            f'<tr><th>Scan result</th><td>{e(item["status"])}: {e(item["reason"])} Tries so far: {item["tries"]}.</td></tr>'
            f'<tr><th>Model said</th><td>{e(item["model_reason"] or "No model answer.")}</td></tr>'
            f'<tr><th>Scan saved</th><td>{saved}</td></tr>'
            f'<tr><th>Screenshot</th><td>{shown}</td></tr></table>'
            f'<details><summary>Page text the scan saved ({len(item["body"])} characters)</summary>'
            f'<pre>{e(item["body"]) or "(empty)"}</pre></details>{picture}</section>')
    index = ''.join(f'<li><a href="#f{number}">{e(item["title"] or item["url"])}</a>: {e(item["status"])}</li>'
                    for number, item in enumerate(items, 1))
    return (f'<!doctype html><meta charset="utf-8"><meta name="color-scheme" content="light dark">'
            f'<title>Failed reviews</title><style>{STYLE}</style>'
            f'<h1>Failed reviews: {len(items)}</h1><p>Review step folder: {e(str(step))}</p>'
            f'<ol>{index}</ol>{"".join(cards)}')


def write(step):
    """Write failures.json and failures.html in the step folder. Return the page path, or None with no failure."""
    step = Path(step)
    items = failures(step)
    if not items:
        return None
    storage.write_json(step / 'failures.json', [{k: v for k, v in item.items() if k != 'body'} for item in items],
                       indent=2)
    storage.write_text(step / 'failures.html', render(items, step))
    return step / 'failures.html'
