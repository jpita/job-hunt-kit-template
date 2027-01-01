"""Exercise the daily launcher with isolated postings and simulated services."""

from datetime import date, timedelta
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from scan_fixture import EXTRA, SCAN, SEARCH


FAST = 'https://boards.greenhouse.io/fixture/jobs/12345'
SLOW_CHECK = 'https://boards.greenhouse.io/fixture/jobs/12346'
SLOW_REVIEW = 'https://boards.greenhouse.io/fixture/jobs/12347'
SLOW_GOOGLE = 'https://boards.greenhouse.io/fixture/jobs/12348'
REVIEWED = 'https://www.linkedin.com/jobs/view/1234567890/'
FAST_ID = 'greenhouse:fixture:12345'
SLOW_REVIEW_ID = 'greenhouse:fixture:12347'
SLOW_GOOGLE_ID = 'greenhouse:fixture:12348'
MODEL = 'claude-haiku-5-5'
DECISION = dict(bucket='clean', access_status='live', location_eligible='yes', software_qa='yes',
                arrangement='remote', legal_restriction=False, reason='Remote QA work in Brazil.',
                evidence_ids=['e0001'])


def fixture_job(url):
    companies = {FAST: 'New Fixture', SLOW_CHECK: 'Slow Check', SLOW_REVIEW: 'Slow Review',
                 SLOW_GOOGLE: 'Slow Google', REVIEWED: 'Reviewed Fixture'}
    company = companies[url]
    return dict(url=url, title=f'Senior QA Engineer at {company}', company=company,
                loc='Remote Brazil', remote=True, body='Build automated tests. Remote in Brazil.')


def fixture_reply(request):
    if isinstance(request, list):
        if request[0] == SLOW_GOOGLE:
            time.sleep(25)
        return 'live', fixture_job(request[0])
    if request.get('mode') == 'confirm':
        url = request['row']['url']
        if url == SLOW_REVIEW:
            time.sleep(25)
        return dict(source=dict(access_status='live', job=fixture_job(url)), model=MODEL, effort='high',
                    value=dict(DECISION, model=MODEL, effort='high', category='Clean', seconds=0.1,
                               usage=None, evidence=['Remote in Brazil.']))
    if request['url'] == SLOW_CHECK:
        time.sleep(25)
    return 'live', request['url'], None


def fixture_worker(_script, **_options):
    from run_limited import LinkWorker

    worker = LinkWorker(__file__, seconds=1)
    worker.command = [sys.executable, '-B', __file__, '--fixture-worker']
    return worker


def fixture_stage(argv):
    script, *args = argv
    name = Path(script).name
    state = Path(os.environ['JOBKIT_ME']) / 'scan'
    scenario = os.environ['JOBKIT_FIXTURE_SCENARIO']

    if name == 'run_limited.py':
        os.execv(sys.executable, [sys.executable, '-B', script, *args])
    if name == '-c':
        import config

        query = args[0]
        key = re.search(r"getattr\(config.S, '([A-Z_]+)'", query)
        if key:
            value = getattr(config.S, key[1], None)
            if 'print(getattr' in query:
                print(value)
                return 0
            return int(not value)
        if 'scan_agent.LAUNCHER.is_file()' in query:
            import scan_agent

            return int(not scan_agent.LAUNCHER.is_file())
        raise SystemExit('Unexpected configuration probe')

    with (state / 'fixture-stages.jsonl').open('a') as log:
        print(json.dumps([name, *args]), file=log)
    sys.argv = [script, *args]
    if name == 'scan.py':
        urls = [FAST, SLOW_CHECK, SLOW_REVIEW] if scenario == 'timeouts' else [FAST]
        boards = {url: dict(fixture_job(url), date=date.today().isoformat()) for url in urls}
        (state / 'board-seen.json').write_text(json.dumps(boards))
    elif name == 'harvest.py':
        if scenario == 'google-fallback':
            import runlog

            runlog.record('google', ok=False, why='Fixture Google search blocked')
            return 3
        urls = [SLOW_GOOGLE, FAST] if scenario == 'timeouts' else [FAST]
        (state / f'harvest-{date.today()}.json').write_text(json.dumps({'jobs': urls}))
    elif name == 'google_scan.py':
        import google_scan

        with fixture_worker(script) as worker:
            status = google_scan.main(worker.request)
        pending = state / 'agent-check-pending.json'
        (state / 'pending-after-google.json').write_text(pending.read_text())
        return status
    elif name == 'verify.py':
        import verify

        with patch.object(verify, 'LinkWorker', fixture_worker):
            return verify.main()
    elif name == 'scan_agent.py':
        import scan_agent

        with patch.object(scan_agent, 'LinkWorker', fixture_worker):
            return scan_agent.main(args)
    elif name == 'report.py':
        import report

        return report.main()
    elif name == 'runlog.py':
        import runlog

        return runlog.main()
    elif name not in ('discover.py', 'notify.py', 'share_email.py', 'cleanup_work.py', 'chrome_tabs.py',
                      'claude_login.py', 'old_links.py'):
        raise SystemExit(f'Unexpected fixture stage: {name}')
    return 0


class DailyDryRun(unittest.TestCase):
    def run_daily(self, scenario):
        scratch = tempfile.TemporaryDirectory(prefix='job-scan-dry-run-')
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name)
        me = root / 'me'
        state = me / 'scan'
        state.mkdir(parents=True)
        skill = root / 'classifier'
        (skill / 'scripts').mkdir(parents=True)
        (skill / 'scripts/classify.py').touch()
        (skill / 'SKILL.md').touch()
        (skill / 'schema.json').write_text(json.dumps({'required': list(DECISION)}))
        settings = {**EXTRA, **SEARCH, 'CLASSIFY_SKILL': str(skill), 'SHARE_EMAIL': True}
        (me / 'search.py').write_text(''.join(f'{k} = {value!r}\n' for k, value in settings.items()))
        if scenario == 'google-fallback':
            yesterday = (date.today() - timedelta(days=1)).isoformat()
            history = [dict(fixture_job(url), bucket='check', first_seen=yesterday, closed='',
                            hard=[], soft=[]) for url in (FAST, REVIEWED)]
            (state / 'google-seen.json').write_text(json.dumps(history))
            reviewed = dict(DECISION, date=yesterday, bucket='check', arrangement='unclear')
            (state / 'review-decisions.json').write_text(json.dumps({REVIEWED: reviewed}))

        python = root / 'fixture-python'
        command = shlex.join([sys.executable, '-B', str(Path(__file__).resolve()), '--fixture-stage'])
        python.write_text(f'#!/bin/bash\nexec {command} "$@"\n')
        python.chmod(0o700)
        env = dict(PATH=os.defpath, JOBKIT_ME=str(me), PYTHON=str(python), JOBKIT_DRY_RUN_FIXTURE='1',
                   JOBKIT_FIXTURE_SCENARIO=scenario, NVM_DIR=str(root / 'no-nvm'), TZ='UTC',
                   JOB_SCAN_AGENT='claude', JOB_SCAN_CLAUDE_MODEL='haiku', JOB_SCAN_EFFORT='high',
                   JOBKIT_REVIEW_MODE='model')
        result = subprocess.run(['/bin/bash', str(SCAN / 'daily-agent.sh')], env=env,
                                capture_output=True, text=True, timeout=30)
        diagnostics = '\n'.join(f'{log.name}: {log.read_text()[-450:]}' for log in state.glob('*.err.log')
                                if log.stat().st_size)
        self.assertTrue((state / 'report.html').is_file(), result.stderr + diagnostics)
        self.assertFalse((state / '.daily.lock').exists())
        return state, result.returncode

    def test_success_saves_review_and_final_report(self):
        state, status = self.run_daily('success')
        self.assertEqual(status, 0)
        self.assertEqual(json.loads((state / 'review-decisions.json').read_text())[FAST_ID]['bucket'], 'clean')
        self.assertIn(fixture_job(FAST)['title'], (state / 'report.html').read_text())
        self.assertTrue(next(row for row in reversed(json.loads((state / 'runs.json').read_text()))
                             if row['kind'] == 'daily')['ok'])
        stages = [json.loads(line) for line in (state / 'fixture-stages.jsonl').read_text().splitlines()]
        self.assertIn(['share_email.py', '--queue'], stages)

    def test_timeouts_preserve_pending_review_and_other_results(self):
        state, status = self.run_daily('timeouts')
        self.assertEqual(status, 0)
        google_pending = json.loads((state / 'pending-after-google.json').read_text())
        self.assertIn('timed out', google_pending[SLOW_GOOGLE_ID]['row']['soft'][0])
        links = json.loads((state / 'link-checks.json').read_text())
        self.assertEqual(links[SLOW_CHECK]['status'], 'unknown')
        self.assertIn('timed out', links[SLOW_CHECK]['reason'])
        self.assertEqual(links[FAST]['status'], 'live')
        pending = json.loads((state / 'agent-check-pending.json').read_text())
        self.assertEqual(pending[SLOW_REVIEW_ID]['status'], 'pending')
        self.assertIn('timed out', pending[SLOW_REVIEW_ID]['reason'])
        self.assertIn(FAST_ID, json.loads((state / 'review-decisions.json').read_text()))
        html = (state / 'report.html').read_text()
        awaiting = html.partition('<details id="awaiting"')[2].partition('</details>')[0]
        self.assertIn(f'data-job-url="{SLOW_REVIEW}"', awaiting)
        self.assertIn('share_email.py', (state / 'fixture-stages.jsonl').read_text())

    def test_google_fallback_keeps_prior_review_when_url_is_unsupported(self):
        state, status = self.run_daily('google-fallback')
        self.assertEqual(status, 1)
        self.assertIn(REVIEWED, json.loads((state / 'review-decisions.json').read_text()))
        pending = json.loads((state / 'pending-after-google.json').read_text())
        self.assertFalse(REVIEWED in pending,
                         'Google fallback requeued a reviewed LinkedIn posting it could not parse.')


if __name__ == '__main__':
    sys.path.insert(0, str(SCAN))
    args = sys.argv[1:]
    if args[:1] == ['--fixture-stage']:
        sys.exit(fixture_stage(args[1:]))
    if args == ['--fixture-worker']:
        from run_limited import serve_links

        serve_links(fixture_reply)
    else:
        unittest.main(verbosity=2)
