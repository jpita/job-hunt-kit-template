"""Run small live checks of Job Scan steps in isolated state."""

import argparse
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from zoneinfo import ZoneInfo


SCAN = Path(__file__).resolve().parent
BOARD_SAMPLES = {'greenhouse': 'elastic', 'lever': 'palantir', 'ashby': 'ramp'}
SAMPLE = dict(url='https://boards.greenhouse.io/job-scan-probe/jobs/9000000000001',
              title='Senior Example Role', company='Job Scan Health Probe',
              loc='Remote Exampleland', remote=True,
              body='This is a fully remote position in Exampleland. The work matches the configured role.')


class Skipped(Exception):
    pass


def enabled(name):
    import config

    if not getattr(config.S, name, False):
        raise Skipped(f'{name} is off in search.py')


def json_get(url):
    request = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
    with urllib.request.urlopen(request, timeout=15) as response:
        return json.load(response)


def setup():
    import config
    import scan_agent

    ZoneInfo(config.TIMEZONE or 'UTC')
    seed_local_report()
    with tempfile.TemporaryDirectory(dir=config.STATE) as scratch:
        result = scan_agent.snapshot(Path(scratch) / 'snapshot.json')
    if result['jobs'] != 1:
        raise ValueError('Temporary snapshot did not contain the sample posting')
    return f'settings loaded and temporary snapshot written ({result["jobs"]} postings)'


def gupy():
    from urllib.parse import urlencode

    if not (Path(os.environ['JOBKIT_CHECK_SOURCE']) / 'sources' / 'brazil_jobs.py').is_file():
        raise Skipped('Gupy source is not configured')
    query = urlencode({'jobName': 'QA', 'limit': 1, 'offset': 0})
    rows = json_get('https://portal.gupy.io/api/job-search/jobs?' + query)['data']
    if not isinstance(rows, list) or not rows or not rows[0].get('jobUrl'):
        raise ValueError('Gupy returned no posting to validate')
    return 'Gupy returned a posting from one QA search'


def discovery():
    import discover

    discover.PER_PAGE = 1
    result = discover.gh_search('jobs.lever.co', 1)
    if result is None or not isinstance(result.get('items'), list):
        raise ValueError('GitHub code search failed using the scanner’s gh CLI')
    return f'GitHub code search returned {len(result["items"])} sample matches'


def board_sample(provider):
    import scan

    slug = BOARD_SAMPLES[provider]
    rows = scan.SOURCES[provider](slug)
    if rows is None:
        raise ValueError(f'{provider} board API failed for {slug}')
    postings = [row for row in rows if row.get('url') and row.get('title') and row.get('body')]
    if not postings:
        raise ValueError(f'{provider} responded, but {slug} returned no complete posting to validate')
    return postings


def boards():
    results, problems = [], []
    for provider in BOARD_SAMPLES:
        try:
            results.append(f'{provider} {len(board_sample(provider))} complete postings')
        except (ValueError, KeyError, TypeError) as error:
            problems.append(str(error))
    if problems:
        raise ValueError('; '.join(problems + results))
    return '; '.join(results)


def google():
    import harvest

    queries = harvest.queries()
    if not queries:
        raise Skipped('No Google queries configured')
    page = harvest.read(queries[0])
    found = harvest.google_jobs(page)
    if page.get('http_status') not in (None, 0, 200) or not found:
        raise ValueError(f'Chrome returned HTTP {page.get("http_status") or "unknown"}; '
                         f'found {len(found)} supported job URLs in one search')
    return f'one configured search returned {len(found)} supported job URLs'


def sample_posting(provider='greenhouse'):
    row = board_sample(provider)[0]
    return {**row, 'src': provider, 'company': BOARD_SAMPLES[provider]}


def google_posting():
    import google_scan

    # Lever's hosted URL has a board hostname supported by the Google parser.
    url = sample_posting('lever')['url']
    posting = google_scan.parse(url)
    if not posting:
        raise ValueError('Google posting parser could not recognize the sample board URL')
    state, result = google_scan.read_posting((url, posting))
    if state != 'live' or not result.get('body'):
        raise ValueError(f'Google posting reader returned {state} for a live board sample')
    return 'parsed and read one live Lever job using the Google posting reader'


def verify_posting():
    import verify

    row = sample_posting()
    (_, (status, link, _, reason, _)), = verify.check_rows([row])
    if status != 'live' or not link:
        raise ValueError(reason or f'posting check returned {status} with no confirmed working link')
    return 'verification worker confirmed one live posting and its application link'


def linkedin():
    import linkedin_scan

    enabled('LINKEDIN_SCAN')
    if not linkedin_scan.SEARCHES:
        raise Skipped('No LinkedIn searches configured')
    linkedin_scan.SEARCHES = linkedin_scan.SEARCHES[:1]
    result = linkedin_scan.read_jobs()
    if result['status'] != 'ok' or not result['items']:
        raise ValueError(f'{result["status"]}; {len(result["items"])} jobs parsed')
    return f'one configured LinkedIn jobs search returned {len(result["items"])} jobs'


def linkedin_feed():
    import linkedin_scan

    enabled('LINKEDIN_SCAN')
    result = linkedin_scan.read_feed()
    if result['status'] != 'ok' or not result['items']:
        raise ValueError(f'{result["status"]}; {len(result["items"])} feed posts parsed')
    return f'connected Chrome profile read {len(result["items"])} feed posts'


def gmail():
    import config
    import gmail_check

    enabled('GMAIL_CHECK')
    source = Path(os.environ['JOBKIT_CHECK_SOURCE'])
    if (source / 'scan/work/desktop-gmail-handoff/active').exists():
        raise Skipped('Gmail uses the desktop handoff; this check does not create a live request')
    probe = {key: SAMPLE[key] for key in ('url', 'title', 'company')}
    result, = gmail_check.check_batch([probe], config.STATE / 'gmail-probe')
    if result['match'] != 'none':
        raise ValueError('Gmail did not complete the read-only search for the synthetic posting ID')
    return 'production Gmail reader completed a read-only search for a synthetic posting'


def reported():
    import reported_check

    enabled('REPORTED_CHECK')
    state, job = reported_check.read(sample_posting())
    if state != 'live' or not job.get('body'):
        raise ValueError(f'reported-posting reader returned {state} for a live board sample')
    return 'reported-posting reader retrieved one live sample; no report resolved'


def review():
    import config
    import scan_agent

    audit = config.STATE / 'review-probe'
    audit.mkdir()
    if scan_agent.LAUNCHER.is_file():
        result = scan_agent.classify({'input_type': 'evidence', 'access_status': 'live', 'job': SAMPLE},
                                     audit, scan_agent.shared_classifier())
        return f'{result["model"]} returned a validated {result["bucket"]} verdict for a synthetic posting'
    result = scan_agent.fallback_posting({'job': SAMPLE, 'choice': scan_agent.settings(),
                                         'read_url': SAMPLE['url'], 'context': {}})
    if 'decision' not in result:
        raise ValueError(result.get('error') or result.get('pause') or 'No classification returned')
    return f'fallback reviewer returned a validated {result["decision"]["bucket"]} verdict'


def seed_local_report():
    import bodies
    import config
    import storage

    today = datetime.now(ZoneInfo(config.TIMEZONE or 'UTC')).date().isoformat()
    storage.write_json(config.STATE / 'board-seen.json', {SAMPLE['url']: dict(SAMPLE, date=today)})
    storage.write_json(config.STATE / 'gmail-applications.json', {'checks': {
        SAMPLE['url']: {'match': 'none', 'checked_at': today}}})
    cache = {}
    bodies.put(cache, SAMPLE['url'], SAMPLE)
    bodies.save(cache)


def report_build():
    import report

    seed_local_report()
    report.main()
    if SAMPLE['title'] not in report.OUT.read_text():
        raise ValueError('Temporary report did not contain the sample posting')
    return 'built the report and found the sample posting in it'


def run_history():
    import runlog

    runlog.record('daily', ok=True, exit_code=0)
    if runlog.last('daily', ok_only=False).get('exit_code') != 0:
        raise ValueError('Could not read back the temporary completion record')
    return 'wrote and read back a temporary completion record'


def notification():
    import notify
    import runlog

    runlog.record('verification', ok=False, why='Sample timed-out posting')
    sys.argv = ['notify.py', '--dry']
    output = io.StringIO()
    with redirect_stdout(output):
        notify.main()
    if 'Sample timed-out posting' not in output.getvalue():
        raise ValueError('Notification preview did not include the sample failure')
    return 'rendered a failure notification preview; no notification displayed'


def share_email():
    import runlog
    import share_email as mail

    enabled('SHARE_EMAIL')
    if not mail.RECIPIENT:
        raise ValueError('Sharing is enabled but the recipient setting is empty')
    seed_local_report()
    runlog.record('daily', ok=True, exit_code=0)
    output = io.StringIO()
    with redirect_stdout(output):
        mail.queue({'runs': [], 'emails': [], 'sent_roles': []}, dry=True)
    item = json.loads(output.getvalue())
    if item['status'] != 'pending' or SAMPLE['url'] not in item['message']['body']:
        raise ValueError('Sharing preview did not include the sample posting')
    return 'built a sharing-email queue preview; no mail queued or sent'


def cleanup():
    import cleanup_work
    import config

    marker = config.STATE / 'recall-sample/1/done'
    marker.parent.mkdir(parents=True)
    marker.touch()
    output = io.StringIO()
    with redirect_stdout(output):
        cleanup_work.cleanup(apply=False)
    if not marker.is_file() or 'old scan work: 1 items' not in output.getvalue():
        raise ValueError('Cleanup preview did not identify and retain the sample folder')
    return 'identified a completed work folder in preview mode'


def tabs():
    import chrome_tabs

    problem = chrome_tabs.check()
    if problem:
        raise ValueError(problem)
    return 'this process may list and close Chrome tabs'


def report_server():
    import config

    result = json_get(f'http://127.0.0.1:{int(config.PORT)}/version')
    if not result.get('version'):
        raise ValueError('Report server returned no version')
    return 'local report server answered its version endpoint'


CHECKS = {
    'setup': (15, setup), 'gupy': (20, gupy), 'discovery': (25, discovery), 'boards': (85, boards),
    'linkedin': (150, linkedin), 'linkedin-feed': (150, linkedin_feed), 'google': (150, google),
    'google-posting': (60, google_posting), 'verify': (75, verify_posting),
    'gmail': (120, gmail), 'reported': (60, reported), 'review': (120, review),
    'report': (20, report_build), 'notify': (15, notification), 'runlog': (15, run_history),
    'share-email': (15, share_email), 'cleanup': (15, cleanup), 'report-server': (10, report_server),
    'tabs': (30, tabs),
}


def probe_result(name):
    errors = io.StringIO()
    try:
        with redirect_stdout(io.StringIO()), redirect_stderr(errors):
            detail = CHECKS[name][1]()
    except Skipped as error:
        print(f'SKIP {name}: {error}', flush=True)
        return 0
    except Exception as error:
        detail = ' '.join(str(error).split())[:240] or type(error).__name__
        if name == 'discovery' and errors.getvalue().strip():
            detail += ' · ' + errors.getvalue().strip()[-160:]
        print(f'FAIL {name}: {detail}', flush=True)
        return 1
    print(f'PASS {name}: {detail}', flush=True)
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('steps', nargs='*', metavar='STEP', help='checkable steps: ' + ', '.join(CHECKS))
    parser.add_argument('--list', action='store_true', help='list available checks')
    args = parser.parse_args()
    if args.list:
        print('\n'.join(CHECKS))
        return 0
    names = args.steps or list(CHECKS)
    unknown = [name for name in names if name not in CHECKS]
    if unknown:
        parser.error('unknown check: ' + ', '.join(unknown))
    source = Path(os.environ.get('JOBKIT_ME') or SCAN.parent / 'me').resolve()
    if not (source / 'search.py').is_file():
        parser.error(f'Missing scanner settings: {source / "search.py"}')
    failed = False
    for name in names:
        with tempfile.TemporaryDirectory(prefix='job-scan-check-') as directory:
            for settings in ('search.py', 'agent.json', 'preferences.md'):
                if (source / settings).is_file():
                    shutil.copyfile(source / settings, Path(directory) / settings)
            env = dict(os.environ, JOBKIT_ME=directory, JOBKIT_CHECK_SOURCE=str(source))
            seconds = str(CHECKS[name][0])
            result = subprocess.run([sys.executable, '-B', str(SCAN / 'run_limited.py'), seconds, name,
                                     sys.executable, '-B', __file__, '--probe', name],
                                    env=env, capture_output=True, text=True)
            line = result.stdout.strip()
            if line and (result.returncode == 0 or line.startswith('FAIL ')):
                print(line, flush=True)
            else:
                detail = result.stderr.strip()[:240] or f'exited with status {result.returncode}'
                print(f'FAIL {name}: {detail}', flush=True)
            failed |= result.returncode != 0 or not result.stdout
    return int(failed)


if __name__ == '__main__':
    if sys.argv[1:2] == ['--probe']:
        if not os.environ.get('JOBKIT_CHECK_SOURCE'):
            sys.exit('Run health checks through --check')
        sys.exit(probe_result(sys.argv[2]))
    sys.exit(main())
