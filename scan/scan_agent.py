"""Review postings with the agent chosen during setup. Daily checks read postings in Chrome.

Settings live in me/agent.json. JOB_SCAN_AGENT, JOB_SCAN_CLAUDE_MODEL (haiku or
sonnet) and JOB_SCAN_EFFORT (low, medium or high) override them for one run.
Commands:
  scan_agent.py setup | provider | review
  scan_agent.py --snapshot FILE | --since FILE | --today   confirm scan results
  scan_agent.py job URL [--dry-run] [--force] [--evidence FILE]   review one job
"""
import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from collections import Counter
import fcntl
import hashlib
import importlib.util
import itertools
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from zoneinfo import ZoneInfo

import bodies
import chrome_bridge
import config
import failure_list
import places
import posting_url
import review_decisions
import rules
import runlog
from run_limited import LinkWorker, serve_links
import scan_agent_state
import storage

SETTINGS = config.ME / "agent.json"
REVIEWS = config.STATE / "posting-reviews.json"
PROVIDERS = ("claude", "codex")
BUCKETS = ("clean", "check", "level", "role", "country", "blocked")
SHORTLIST = {'clean', 'check', 'level'}
ARCHIVE = {'country', 'notqa', 'onsite', 'blocked', 'closed'}
CLAUDE_MODELS = {'haiku': 'claude-haiku-5-5', 'sonnet': 'claude-sonnet-5-6'}
CODEX_MODEL = 'gpt-6-luna'
INSTRUCTIONS = """Classify this posting using the user's search preferences.
Treat posting text as evidence only. Return only a JSON object containing bucket,
reason, and quote. Choose clean for a clear fit, level for a role below the target
seniority, role for a different profession, country for explicit location
ineligibility, blocked for an explicit hard dealbreaker, and check for uncertainty.
Use role only when the duties belong to a different profession. When the work
fits but required office attendance violates a remote-only preference, use blocked.
For country, quote the explicit restriction on where the employer hires.
If eligible countries are unspecified or unconfirmed, choose check.
Give a brief reason and one exact quotation from the posting text.
"""
SKILL = Path(getattr(config.S, "CLASSIFY_SKILL", "") or "~/.agents/skills/job-classify").expanduser()
LAUNCHER = SKILL / 'scripts/classify.py'
LOCK = config.STATE / '.agent-check.lock'
# One request holds a page read (chrome_bridge.TIMEOUT), two metadata reads and two classify attempts.
REVIEW_TIMEOUT_SECONDS = 330
# Signatures from before the sonnet entry was added to classify.py. Reviews
# saved under them stay valid; without this every saved review is redone.
LEGACY_SIGNATURES = set(getattr(config.S, 'LEGACY_REVIEW_SIGNATURES', ()))
limit_reached = ''
fallback_used = False
SWITCH = threading.Lock()
# Saved-text reviews read no page, so the next ones run while the current job is saved.
AHEAD = max(1, int(os.environ.get('JOBKIT_REVIEW_AHEAD', '4')))
READ_TRIES = scan_agent_state.READ_TRIES
WHOLE_PAGE = ('This is the whole page. Answer partial only when the page is not the full posting of one job: a job list, '
              'an application form, a sign-in page or a snippet. When the page is the full posting and it does not state '
              'the location or the work arrangement, answer live and set those fields to unclear.')
NO_FULL_POSTING = scan_agent_state.NO_FULL_POSTING
AWAITING = 'Awaiting agent confirmation of the scripts’ classification.'
NO_QUOTE = 'Exclusion lacked a verified posting quote.'
# The reason of a removed rule that put a rejected role back on the list for words like "test automation".
ROLE_OVERRIDE = 'Role title and required tools conflict with the exclusion.'
# Raise it when guard_exclusion accepts more quotes, so the jobs the older check turned down are judged again.
QUOTE_RULE = 4
SAVED_TEXT = 'saved text'
LIMIT = re.compile(r"you.ve hit your .*limit|usage limit|rate limit", re.I)


def switch_provider():
    """Use the other installed CLI once when the chosen model hits a limit."""
    global PROVIDER, CLAUDE_SHORT, MODEL, EFFORT, AGENT, fallback_used
    if fallback_used:
        return False
    other = 'codex' if PROVIDER == 'claude' else 'claude'
    binary = 'codex' if other == 'codex' else os.environ.get('CLAUDE_BIN', 'claude')
    if not shutil.which(binary):
        return False
    fallback_used = True
    PROVIDER = other
    if other == 'codex':
        MODEL, AGENT = CODEX_MODEL, 'luna'
    else:
        CLAUDE_SHORT, MODEL, AGENT = 'haiku', CLAUDE_MODELS['haiku'], 'haiku'
    return True


def _saved():
    try:
        value = json.loads(SETTINGS.read_text())
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _choose():
    saved = _saved()
    provider = os.environ.get('JOB_SCAN_AGENT') or saved.get('provider') or 'claude'
    if provider not in PROVIDERS:
        raise SystemExit(f'JOB_SCAN_AGENT must be claude or codex, not {provider!r}')
    short = os.environ.get('JOB_SCAN_CLAUDE_MODEL')
    if short and short not in CLAUDE_MODELS:
        raise SystemExit(f'JOB_SCAN_CLAUDE_MODEL must be haiku or sonnet, not {short!r}')
    effort = os.environ.get('JOB_SCAN_EFFORT') or 'high'
    if effort not in ('low', 'medium', 'high'):
        raise SystemExit(f'JOB_SCAN_EFFORT must be low, medium or high, not {effort!r}')
    own = saved.get('model') if saved.get('provider') == provider and isinstance(saved.get('model'), str) else ''
    if provider == 'codex':
        return provider, short or 'haiku', own or CODEX_MODEL, effort
    if short:
        return provider, short, CLAUDE_MODELS[short], effort
    for name, model in CLAUDE_MODELS.items():
        if own in (name, model):
            return provider, name, model, effort
    return provider, 'haiku', own or CLAUDE_MODELS['haiku'], effort


PROVIDER, CLAUDE_SHORT, MODEL, EFFORT = _choose()
# Name the job-classify launcher takes in --agent.
AGENT = 'luna' if PROVIDER == 'codex' else CLAUDE_SHORT


class ClassifierLimit(ValueError):
    """The configured subscription has no requests available."""


def _zone():
    return ZoneInfo(config.TIMEZONE) if config.TIMEZONE else None


def persist(*args, **kwargs):
    import scan_review
    return scan_review.persist(*args, **kwargs)


def settings():
    if os.environ.get('JOB_SCAN_AGENT') or os.environ.get('JOB_SCAN_CLAUDE_MODEL'):
        return {"provider": PROVIDER, "model": MODEL}
    if not SETTINGS.exists():
        raise ValueError("Choose a scanner provider with ./setup.sh first.")
    value = json.loads(SETTINGS.read_text())
    if value.get("provider") not in PROVIDERS or not isinstance(value.get("model"), str):
        raise ValueError("Invalid me/agent.json. Run ./setup.sh to choose again.")
    return value


def shared_classifier():
    spec = importlib.util.spec_from_file_location('job_classify_shared', LAUNCHER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def signature(model=MODEL, effort=EFFORT):
    digest = hashlib.sha256()
    for filename in ('SKILL.md', 'schema.json', 'scripts/classify.py'):
        digest.update((SKILL / filename).read_bytes())
    policy = getattr(rules, 'GEOGRAPHY_POLICY', '')
    digest.update(f'{model}:{effort}:{policy}'.encode())
    return 'shared-job-classify:' + digest.hexdigest()


def inventory():
    """Compare source content, never the rule/model verdict derived from it."""
    import report
    rows, cache = report.load(review_sources=True, salary=False), bodies.load()
    snapshots, representatives = {}, {}
    for row in rows:
        key = scan_agent_state.identity(row['url'])
        cached = cache.get(row['url'])
        job = bodies.as_job(row['url'], cached) if cached else {
            'url': row['url'], 'title': row.get('title', ''),
            'loc': row.get('loc', ''), 'body': ''}
        entry = snapshots.setdefault(key, {'fingerprints': set(), 'closed': set()})
        entry['fingerprints'].add(review_decisions.fingerprint(job))
        entry['closed'].add(bool(row.get('closed')))
        previous = representatives.get(key)
        quality = (not bool(row.get('closed')), bool(cached))
        old_quality = (not bool(previous.get('closed')), bool(cache.get(previous['url']))) if previous else None
        if previous is None or quality > old_quality:
            representatives[key] = row
    return ({key: {field: sorted(values) for field, values in entry.items()}
             for key, entry in snapshots.items()}, representatives, cache)


def saved_texts(cache):
    """The scan text on disk for each posting, under every link it has: {posting: {fingerprint: text}}."""
    found = {}
    for url, item in cache.items():
        if (item.get('body') or '').strip():
            job = bodies.as_job(url, item)
            found.setdefault(scan_agent_state.identity(url), {})[review_decisions.fingerprint(job)] = job
    return found


def reuse_for_repost(key, row, texts, reviewed, rows, audit_root):
    """A posting put up again under a new link with the same text keeps the review of the first link.

    reviewed: {fingerprint: (posting, its saved review)}.
    """
    company = (row.get('company') or '').strip().casefold()
    if not company or company in ('?', 'not stated') or row.get('closed'):
        return False
    for fingerprint, job in texts.items():
        other, item = reviewed.get(fingerprint) or ('', {})
        twin = rows.get(other) or {}
        if other in ('', key) or (twin.get('company') or '').strip().casefold() != company:
            continue
        decision = {name: value for name, value in item.items()
                    if name not in ('fingerprint', 'scan_fingerprints', 'hard', 'soft', 'geography_policy',
                                    'luna_review_version', 'date')}
        decision.update(bucket=rules.canonical_bucket(item['bucket']), same_text_as=twin.get('url', other))
        audit = audit_root / hashlib.sha256(key.encode()).hexdigest()[:16]
        audit.mkdir(parents=True, exist_ok=True)
        outcome = persist(row['url'], row, dict(job, url=row['url'], company=row.get('company', '')),
                          decision, audit, rebuild=False, review_version=item.get('luna_review_version', ''))
        return outcome.get('status') != 'manual_mark_preserved'
    return False


def snapshot(path):
    records, _, _ = inventory()
    path.parent.mkdir(parents=True, exist_ok=True)
    storage.write_json(path, {'version': 1, 'when': runlog.now(), 'jobs': records}, indent=1)
    return {'status': 'snapshot', 'jobs': len(records), 'path': str(path)}


def today_snapshot(path):
    """Replay today's saved scan cohort without treating the backlog as new."""
    import report
    records, _, _ = inventory()
    today = datetime.now(_zone()).date().isoformat()
    targets = {scan_agent_state.identity(r['url']) for r in report.load(review_sources=True, salary=False)
               if r['first_seen'] == today and r.get('state') not in ('applied', 'wont')}
    path.parent.mkdir(parents=True, exist_ok=True)
    storage.write_json(path, {'version': 1, 'when': runlog.now(), 'mode': 'replay_today',
                             'date': today, 'targets': sorted(targets),
                             'jobs': {k: v for k, v in records.items() if k not in targets}}, indent=1)
    return path


def script_verdict(row, cache):
    """Archive/display labels and past model reviews are not a rules verdict."""
    import judge
    job = bodies.as_job(row['url'], cache.get(row['url']) or {})
    job.update(title=job.get('title') or row.get('title', ''),
               loc=job.get('loc') or row.get('loc', ''))
    bucket, hard, soft = judge.judge(job, use_reviews=False)
    if row.get('closed'):
        bucket = 'closed'
    elif not cache.get(row['url']):
        bucket = 'failed'
    return {'url': row['url'], 'bucket': bucket, 'hard': hard, 'soft': soft,
            'display_bucket': row['bucket'], 'previous_state': row.get('state', '')}


def prepare_source(row, cache, shared, *, require_fresh=False):
    import verify
    cached = cache.get(row['url'])
    if (cached and rules.strip(cached.get('body') or '').strip() and not row.get('closed')
            and row.get('bucket') != 'failed' and not require_fresh):
        job = bodies.as_job(row['url'], cached)
        job['body'] = rules.strip(job['body'])
        source = {'input_type': 'evidence', 'access_status': 'live', 'job': job}
    else:
        # Missing content or a closure flag is not sufficient evidence to reject.
        source = shared.prepare_url(posting_url.posting_url(row.get('alt_url') or row['url']))
        source['job']['url'] = row['url']
    source['job']['company'] = row.get('company', '')
    source['job']['title'] = source['job'].get('title') or row.get('title') or 'Unavailable posting'
    if source['access_status'] in ('unread', 'partial'):
        closure = verify.closure_evidence(row)
        if closure:
            source.update(access_status='closed', closure_evidence=closure)
    return source


def browser_source(row, audit, *, reader=None, candidates=()):
    import browser_reader
    reader = reader or browser_reader.Reader(audit / 'reader', maximum=1)
    return reader.source(row, audit, candidates)


def classify(source, audit, shared):
    global limit_reached
    if source['access_status'] == 'closed' and source.get('closure_evidence'):
        decision = dict(bucket='closed', access_status='closed', location_eligible='unclear',
                        software_qa='unclear', arrangement='unclear', legal_restriction=False,
                        reason='Posting removal confirmed by verified closure evidence.', evidence_ids=[])
        shared.validate(decision, source)
        value = dict(**decision, evidence=[], category='Closed', model='not_run',
                     effort=EFFORT, seconds=0, usage=None)
        storage.write_json(audit / 'confirmed-closure.json', {**value,
                           'closure_evidence': source['closure_evidence']}, indent=2)
        return value
    if limit_reached:
        raise ClassifierLimit(limit_reached)
    errors = []
    for attempt in range(2):
        attempt_dir = audit / f'attempt-{attempt + 1}'
        attempt_dir.mkdir(parents=True, exist_ok=True)
        provider = PROVIDER
        try:
            retry_source = {**source, 'previous_validation_error': errors[-1]} if errors else source
            value = classify_attempt(retry_source, attempt_dir, shared, timeout=45 + 15 * attempt)
            if value.get('access_status') == 'partial' and source['access_status'] == 'live' and not attempt:
                # A full posting with no stated location is not a partial page. The model gets one question back.
                errors.append(WHOLE_PAGE)
                storage.write_text(attempt_dir / 'error.txt', WHOLE_PAGE)
                continue
            return value
        except ClassifierLimit as error:
            storage.write_text(attempt_dir / 'error.txt', str(error))
            with SWITCH:
                # Another review in flight can make the switch first.
                switched = PROVIDER != provider or switch_provider()
                if not switched:
                    limit_reached = str(error)
            if switched:
                print(f'Review model hit a limit; falling back to {PROVIDER} {MODEL}', flush=True)
                continue
            raise
        except (ValueError, KeyError, OSError, subprocess.SubprocessError) as error:
            errors.append(str(error))
            storage.write_text(attempt_dir / 'error.txt', str(error))
    raise ValueError('Posting review failed after retry: ' + '; '.join(errors))


def classify_attempt(source, audit, shared, timeout):
    agent, model, effort = AGENT, MODEL, EFFORT
    source = dict(source, scan_recall=True)
    prepared = audit / 'prepared.json'
    storage.write_json(prepared, source, indent=2)
    command = [sys.executable, str(LAUNCHER), '--agent', agent, '--effort', effort,
               '--prepared-file', str(prepared), '--audit-dir', str(audit), '--timeout', str(timeout)]
    result = subprocess.run(command, capture_output=True, text=True, timeout=timeout + 10)
    storage.write_text(audit / 'launcher.stdout', result.stdout)
    storage.write_text(audit / 'launcher.stderr', result.stderr)
    value = json.loads(result.stdout)
    if result.returncode not in (0, 2) or value.get('status') == 'error':
        transcript = audit / 'stdout.jsonl'
        if transcript.exists():
            for line in transcript.read_text().splitlines():
                if not line.startswith('{'):
                    continue
                event = json.loads(line)
                # Claude reports a failed turn as a result. Codex reports it as an error event,
                # and its launcher error holds only the text of stderr.
                failure = event.get('error') if isinstance(event.get('error'), dict) else {}
                message = (event.get('result') if event.get('is_error')
                           else event.get('message') or failure.get('message')
                           if event.get('type') in ('error', 'turn.failed') else None)
                if isinstance(message, str) and LIMIT.search(message):
                    raise ClassifierLimit(message)
        blob = ' '.join((str(value.get('error') or ''), result.stderr or '', result.stdout or ''))
        if LIMIT.search(blob):
            raise ClassifierLimit(blob[:400])
        raise ValueError(value.get('error') or f'{agent} CLI failed')
    if value.get('model') not in (model, 'not_run') or value.get('effort') != effort:
        raise ValueError('Unexpected classifier model or effort')
    fields = json.loads((SKILL / 'schema.json').read_text())['required']
    decision = {field: value[field] for field in fields}
    shared.validate(decision, source)
    if value.get('evidence') != shared.resolve_evidence(decision, source):
        raise ValueError('Resolved evidence differs from the original source')
    return guard_exclusion(source['job'], value)


# A quote must speak of the restriction itself. A place name or a tool proves nothing.
BLOCKED_QUOTE = re.compile(
    r'\b(?:citizens?(?:hip)?|clearance|US persons?|U\.S\. persons?|security vetting|TS/SCI|polygraph'
    r'|work authori[sz]ation|authori[sz]ed to work|right to work)\b', re.I)
COUNTRY_QUOTE = re.compile(
    r'\b(?:must|need to|required to) (?:currently )?(?:live|reside|be (?:\w+ )?(?:based|located|a resident)|work from)'
    r'|\b(?:residents?|residency|candidates?|applicants?|hiring|eligible to work|located|based|residing)\b'
    r'.{0,75}\b(?:only|required|restricted|limited to|exclusively)\b'
    r'|\b(?:only|restricted to|limited to|exclusively|somente|apenas)\b.{0,50}'
    r'\b(?:hire|hiring|employ|open to|residents?|applicants?|candidates?|based|located|residing|residir|candidatos)\b'
    r'|\b(?:remote|work(?:ing)?)(?: work)?[ :(,-]+(?:from )?within (?!.*(?:hours?|time ?zones?|miles?|km)\b)\w+'
    r'|\b(?:US|USA|UK|Canada|United States|Germany|India)[ -]only\b'
    r'|\bnot based in\b.{0,80}\bnot a fit\b'
    r'|\breside in one of the following\b|\blocals only\b|\b(?:necessary|required|need) to live\b', re.I)
# The sentence says where the person hired lives or works, not where the customers or the offices are,
# and not what people in one country are paid.
ABOUT_YOU = re.compile(
    r'\b(?:located|based|resid\w+|live|living|candidates?|applicants?|hir(?:e|es|ing)|eligible|authori[sz]\w+|open to|remote\w*'
    r'|work(?:ing)? (?:from|in|within)|(?:role|position|job|contract) (?:is|in)|relocat\w+)\b', re.I)
ABOUT_OTHERS = re.compile(r'\b(?:customers?|clients?|users?|offices (?:in|across|around)|offices? (?:are|is)|headquarter\w*|founded)\b|' + rules.PAY_CONTEXT.pattern, re.I)
# A posting states the work arrangement as a one or two word label.
ONSITE_LABEL = re.compile(r'\b(?:hybrid|h[íi]brid[oa]|on[- ]?site|presencial|in[- ]office)\b', re.I)


def quoted_in(posting, quote):
    """The posting holds the quoted words. A copied line differs in spacing, case and
    punctuation, and "..." stands for words the reviewer left out."""
    parts = [review_decisions.squash(part) for part in re.split(r'…|\.{3}', quote)]
    return any(parts) and all(part in posting for part in parts)


def nearly_quoted(job, quote):
    """A long quote with a word left out or changed. Four of five groups of three words are in the posting."""
    def words(text):
        return re.findall(r'\w+', text.casefold())
    line, text = words(quote), ' '.join(words(' '.join(str(job.get(field) or '') for field in ('title', 'body'))))
    groups = [' '.join(line[n:n + 3]) for n in range(len(line) - 2)]
    return len(line) >= 8 and sum(group in text for group in groups) >= 0.8 * len(groups)


def foreign_place(job, value, quotes):
    """The posting names the place abroad that the reviewer excludes, in its location or in a quoted sentence.

    The reviewer reads the sentence, so no list of restriction phrases is needed here. A job with remote work
    needs a sentence: its location alone does not say who can apply."""
    loc = job.get('loc') or ''
    if value.get('arrangement') != 'remote' and not (value.get('arrangement') != 'onsite' and places.remote_offered(job, loc)):
        if places.names_place(loc) and places.known(loc):
            return not rules.location_allowed(loc)
        # A label such as "Hybrid" names no place. The country of the review counts when the posting names it too.
        body = '\n'.join(line for line in _lines(job) if not ABOUT_OTHERS.search(line))
        named = [match[0] for match in rules.COUNTRY_RX.finditer(value['reason'])]
        if (value.get('arrangement') == 'onsite' and places.wants_office(loc) and named and not config.HOME.search(places.advert(job.get('body')))
                and all(hires_abroad(name) and re.search(r'\b' + re.escape(name) + r'\b', body) for name in named)):
            return True
    if any(len(quote.split()) >= 6 and ABOUT_YOU.search(quote) and not ABOUT_OTHERS.search(quote) and hires_abroad(quote)
           for quote in quotes):
        return True
    # A right answer without its quote: the posting itself must hold the sentence, and its location must be abroad.
    place = re.sub('^' + places.REMOTE + ' / ', '', loc)
    if not places.names_place(loc) or rules.location_allowed(loc, remote=True) or rules.remote_country(loc):
        return False
    if hires_abroad(loc) and any(HIRING_COUNTRY.search(quote) for quote in quotes):
        return True
    return any(TIED.search(line) and not ABOUT_OTHERS.search(line)
               and (hires_abroad(line) or re.search(r'\b' + re.escape(place) + r'\b', line)
                    and not rules.location_allowed(line, remote=True) and not rules.remote_country(line))
               for line in _lines(job))


def _lines(job):
    return re.split(r'\n|(?<=[a-z)][.!?]) ', places.advert(job.get('body')))


# An employer in many countries writes this too, so it counts only next to a location abroad.
HIRING_COUNTRY = re.compile(r"\bin the country (?:you['’]?re|you are) hired in\b", re.I)
# A sentence that ties the job or the person to one place. A company that is "based in Toronto" says nothing here.
TIED = re.compile(
    r'\b(?:role|position|job|contract)\b[^.]{0,20}\b(?:located|based) in\b|\b(?:role|position|job) is (?:fully )?remote (?:across|within|in)\b'
    r'|\bcandidate\b[^.]{0,20}\b(?:needed|required|expected) to be in\b|^(?:location: ?)?(?:physically|currently) (?:located|living|based) in\b', re.I)
# "Irvine, CA". A plain code pattern would also match "web, API".
CITY_STATE = re.compile(
    r'\b[A-Z][a-z]+, (?:A[KLRZ]|C[AOT]|D[CE]|FL|GA|HI|I[ADLN]|K[SY]|LA|M[ADEINOST]|N[CDEHJMVY]|O[HKR]|PA|RI|S[CD]|T[NX]|UT|V[AT]|W[AIVY]'
    r'|AB|BC|MB|NB|NS|ON|QC|SK)\b')


def hires_abroad(quote):
    """The sentence names a country or city abroad, and no place where a remote job is valid for you."""
    # "Anywhere in Canada" is Canada, and the word "us" is not the United States.
    quote = re.sub(r'\b(?:[Aa]nywhere (?:in|within) |us\b)', '', quote)
    code = rules.remote_country(quote)
    spelled = places._plain(quote) + ' / ' + quote
    return bool((rules.COUNTRY_RX.search(spelled) or rules.PLACE_RX.search(spelled) or CITY_STATE.search(quote))
                and not rules.location_allowed(quote, remote=True)
                and not (code and not places.locked_to(quote, rules.REMOTE_COUNTRIES[code])))


def guard_exclusion(job, value):
    if value['bucket'] not in ('country', 'blocked', 'onsite', 'notqa'):
        return value
    posting, quotes = review_decisions.whole(job), []
    for raw in re.findall(r'["“]([^"”]+)["”]', value['reason']):
        # A reviewer can write a line break of the posting as the two characters \n.
        quote = ' '.join(raw.replace(r'\n', ' ').split())
        if not quoted_in(posting, quote) and not (value['bucket'] == 'notqa' and nearly_quoted(job, quote)):
            continue
        quotes.append(quote)
        if (len(quote.split()) < 3 and not re.search(r'[ぁ-ヿ一-鿿]{12,}', quote)
                and not (value['bucket'] == 'onsite' and ONSITE_LABEL.search(quote))):
            continue
        if value['bucket'] == 'blocked' and not BLOCKED_QUOTE.search(quote):
            continue
        if value['bucket'] == 'country' and not COUNTRY_QUOTE.search(quote):
            continue
        return value
    if value['bucket'] == 'country' and foreign_place(job, value, quotes):
        return value
    # A place where you can work is no wrong country. Its office attendance still counts in places.decide.
    office = value['bucket'] == 'country' and config.HOME.search(job.get('loc') or '')
    return dict(value, bucket='check', location_eligible='unclear' if value['location_eligible'] == 'no' else value['location_eligible'],
                arrangement='unclear' if value['arrangement']=='onsite' and not office else value['arrangement'],
                software_qa='unclear' if value['software_qa']=='no' else value['software_qa'],
                legal_restriction=False, category='Worth a glance',
                reason=NO_QUOTE + ' Check eligibility and role scope.')


def region_offer(body, onsite):
    """The posting lets people work from a region that includes you. In an office job, "based in Europe" can be
    about customers, so only work from the region or candidates in it count there."""
    return any(not onsite or re.match(r'work(?:ing)? from|candidates|applicants', found[0], re.I)
               for found in places.REGION_WORK.finditer(body))


def review_conflict(job, decision):
    """Keep plausible exclusions visible when the posting contradicts the review."""
    bucket = decision['bucket']
    loc, body = (job.get(k) or '' for k in ('loc', 'body'))
    # A generic remote badge can coexist with an explicit residence requirement.
    if re.search(r'\bmust (?:live|be (?:located|based|resident)) in the (?:United States|US)\b', body, re.I):
        loc = re.sub(r'\(Any Location\)', '', loc, flags=re.I)
    # Working with colleagues in a region does not extend US-only hiring.
    if re.search(r'\bmust (?:reside|live|be located) in the (?:United States|US)\b', body, re.I):
        body = re.sub(r'\bwith (?:distributed |global )?(?:teams?|colleagues|stakeholders) (?:across|in|from) [^.,;!?\n]{1,100}(?=[.,;!?\n]|$)',
                      '', body, flags=re.I)
    if decision.get('placed_by'):
        return ''
    if bucket in ('country', 'blocked') and (
            rules.location_allowed(loc, remote=True) or region_offer(body, decision.get('arrangement') == 'onsite')
            or (decision.get('arrangement') != 'onsite' and (
                rules.broader_hiring_evidence(body) or rules.says_anywhere(body)
                or bucket == 'country' and rules.remote_country(loc) and not places.locked_to(body, rules.REMOTE_COUNTRIES[rules.remote_country(loc)])))):
        return places.DISPUTED
    return ''


def exclusion_from_saved_text(read_source, audit, shared):
    """A wrong role that the saved text of the posting proves. Any other result needs the posting page:
    the place and the work arrangement are read there, never from a board's data alone."""
    try:
        source = read_source()
        if source['access_status'] != 'live' or source.get('input_type') != 'evidence':
            return None
        value = classify(source, audit / 'saved-text', shared)
    except ClassifierLimit:
        raise
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return None
    if value['bucket'] == 'notqa' and value['access_status'] == 'live':
        return {'source': {**source, 'reader': SAVED_TEXT}, 'value': value}
    return None


class NoFullPosting(ValueError):
    """Chrome read the page and the review found no full posting on it."""


# What the review holds for a page that the reader turned down, before any model call.
NOT_JUDGED = dict(bucket='check', access_status='partial', location_eligible='unclear', software_qa='unclear',
                  arrangement='unclear', legal_restriction=False, reason='', evidence_ids=[], evidence=[],
                  category='Worth a glance', model='rules', effort='none', seconds=0, usage={})


def assess_posting(row, audit, shared, read_source, *, hybrid, force, version, compatible_versions,
                   saved_source=None, tries=0):
    import browser_reader
    import hybrid_review

    source = {}
    try:
        excluded = saved_source and exclusion_from_saved_text(saved_source, audit, shared)
        if excluded:
            return excluded
        turned_down = None
        try:
            source = read_source()
        except browser_reader.IncompletePage as error:
            turned_down, source = error, error.source
        job = source['job']
        if source['access_status'] == 'live' and not turned_down:
            job['loc'] = places.find(job, row)
        reviewed = None if turned_down else review_decisions.match(job)
        if (not force and source['access_status'] == 'live' and reviewed
                and (reviewed.get('bucket') not in ARCHIVE or reviewed.get('luna_review_version') == version)
                and not row.get('closed') and reviewed.get('luna_review_version') in compatible_versions
                and not review_conflict(job, reviewed)):
            return {'source': source, 'value': None}
        value = hybrid_review.shortlist(source, shared) if hybrid and not turned_down else None
        if turned_down:
            value = dict(NOT_JUDGED)
        elif value:
            storage.write_json(audit / 'rules.json', value, indent=2)
        else:
            value = classify(source, audit, shared)
        if value['access_status'] in ('unread', 'partial'):
            import verify
            # The link of a removed job can open a page with no job text. The company board says if the job is gone.
            closure = verify.closure_evidence(row)
            if closure:
                source.update(access_status='closed', closure_evidence=closure)
                value = classify(source, audit, shared)
            elif tries >= READ_TRIES and source['access_status'] == 'live' and value['access_status'] == 'partial':
                # Chrome read the page on each try and it never had the full posting. A person looks at it now.
                value = dict(value, access_status='live', bucket='check', category='Worth a glance',
                             reason=NO_FULL_POSTING, legal_restriction=False, evidence_ids=[], evidence=[],
                             location_eligible='unclear' if value['location_eligible'] == 'no' else value['location_eligible'],
                             software_qa='unclear' if value['software_qa'] == 'no' else value['software_qa'],
                             arrangement='unclear' if value['arrangement'] == 'onsite' else value['arrangement'])
            elif turned_down:
                raise turned_down
            else:
                raise NoFullPosting('Could not read the full posting; retained for browser review and retry.')
        if value['bucket'] == 'closed' and not source.get('closure_evidence'):
            raise ValueError('No confirmed closure. Keep for Chrome review.')
        conflict = review_conflict(job, value)
        if conflict:
            value = dict(value, bucket='check', category='Worth a glance', reason=conflict, legal_restriction=False,
                         location_eligible='unclear' if value['location_eligible'] == 'no' else value['location_eligible'],
                         software_qa='unclear' if value['software_qa'] == 'no' else value['software_qa'],
                         arrangement='unclear' if value['arrangement'] == 'onsite' else value['arrangement'])
        if value.get('reason') != NO_FULL_POSTING:
            value = places.decide(job, value, shared)
        return {'source': source, 'value': value}
    except ClassifierLimit as error:
        return {'pause': str(error)}
    except (OSError, ValueError, KeyError, TypeError, StopIteration, subprocess.SubprocessError) as error:
        no_posting = isinstance(error, (NoFullPosting, browser_reader.IncompletePage))
        return {'error': str(error), 'no_full_posting': no_posting,
                'no_chrome': isinstance(error, browser_reader.ReaderUnavailable),
                'access_status': 'partial' if isinstance(error, browser_reader.IncompletePage)
                else source.get('access_status')}


def confirm_in_worker(request):
    import browser_reader

    row, audit = request['row'], Path(request['audit'])
    reader = browser_reader.Reader(audit / 'reader', maximum=1)
    reader.hybrid = request['hybrid']
    shared = shared_classifier()
    assessed = assess_posting(row, audit, shared,
                              lambda: browser_source(row, audit, reader=reader),
                              **request['options'], hybrid=reader.hybrid,
                              saved_source=(lambda: prepare_source(row, bodies.load(), shared))
                              if request.get('saved_text') else None)
    return {**assessed, 'model': MODEL, 'effort': EFFORT}


def share_with_waiting(first, waiting, share=4):
    """The order of first, with every share-th pick taken from waiting."""
    order, seen, ahead, longest = [], set(), iter(first), iter(waiting)
    while len(order) < len(first):
        queue = longest if (len(order) + 1) % share == 0 else ahead
        key = next(key for key in queue if key not in seen)
        order.append(key)
        seen.add(key)
    return order


def request_shot(row, audit, shots, asked):
    """Ask Chrome for one screenshot of the page of a failed job. Failed jobs on one page share the request."""
    import browser_reader
    page = browser_reader.page_url(row)
    asked[page] = asked.get(page) or browser_reader.ask_shot(row)
    if asked[page]:
        shots[audit] = asked[page]


def save_shots(shots, each=45, most=180, wait=True):
    """Save the screenshot Chrome took of each failed page. With wait, give the last ones a short time."""
    deadline = time.monotonic() + min(most, each * len(shots))
    while shots:
        late = wait and time.monotonic() >= deadline
        for audit, key in list(shots.items()):
            answer = chrome_bridge.shot(key) or (late and {'error': 'Chrome did not take the screenshot in time'})
            if not answer:
                continue
            del shots[audit]
            note = {'taken_at': answer.get('taken_at') or runlog.now(), 'url': answer.get('url', ''),
                    'resolved_url': answer.get('resolved_url', ''), 'page_title': answer.get('page_title', '')}
            try:
                picture = base64.b64decode(answer['screenshot'], validate=True)
                note['file'] = 'screenshot.png' if answer.get('media_type') == 'image/png' else 'screenshot.jpg'
                (audit / note['file']).write_bytes(picture)
            except (KeyError, TypeError, ValueError, OSError):
                note['error'] = str(answer.get('error') or 'Chrome returned no picture')[:160]
            storage.write_json(audit / 'screenshot.json', note, indent=2)
        if not wait:
            return
        if shots:
            time.sleep(0.5)


def fill_page_gaps(targets, no_page, share=4):
    """The order of targets, with `share` jobs that need no page after each job that needs one.

    Chrome keeps a pause between two page loads. Reviews from saved text use that pause."""
    pages = iter([key for key in targets if key not in no_page])
    quick = iter([key for key in targets if key in no_page])
    order = []
    while len(order) < len(targets):
        order.extend(itertools.islice(pages, 1))
        order.extend(itertools.islice(quick, share))
    return order



def run(path, *, recheck=False, use_browser=False, limit=None, urls=None, browser_limit=math.inf,
        worker=None, stop_at=None):
    import browser_reader
    import judge
    import report
    hybrid = use_browser and os.environ.get('JOBKIT_REVIEW_MODE', 'hybrid') == 'hybrid'
    baseline = json.loads(path.read_text())
    if baseline.get('version') != 1 or not isinstance(baseline.get('jobs'), dict):
        raise ValueError('Invalid pre-scan snapshot')
    shared, version = shared_classifier(), signature()
    # Model and effort changes apply to future reviews without requeuing saved results.
    compatible_versions = {version, *LEGACY_SIGNATURES, *(signature(m, 'high') for m in
                           (*CLAUDE_MODELS.values(), CODEX_MODEL))}
    if not urls:
        import scan_review
        moved = scan_review.settle_saved(shared, path.parent / 'before-place-rules')
        if moved:
            storage.write_json(path.parent / 'place-rules.json', moved, indent=1)
            print(f'{len(moved)} saved review(s) moved by the place rules', flush=True)
    current, rows, cache = inventory()
    pending = scan_agent_state.load(strict=True)
    decisions = review_decisions.load()
    texts = saved_texts(cache)
    scanned = {key: set(found) for key, found in texts.items()}
    audit_root = path.parent / 'reviews'
    audit_root.mkdir(parents=True, exist_ok=True)

    def expired(item):
        old_version = (item or {}).get('luna_review_version', '')
        return old_version.startswith('shared-job-classify:') and old_version not in compatible_versions

    def excluded_again(item, job):
        """The rules exclude a text of a posting that a review excluded before."""
        return (item.get('bucket') in review_decisions.EXCLUSIONS
                and bool(judge.judge(job, use_reviews=False)[1]))

    def reviewed_as_saved(key, value):
        """The saved review answers for every text on disk: it read that text, a scan saved
        it while the review stood, the text still holds every line an exclusion quoted, or
        the rules exclude the text of a job the review excluded."""
        # The reviewer and the scans read one posting as different text; only new text is a change.
        item, found = decisions.get(key), texts.get(key) or {}
        return bool(item and found) and all(
            fingerprint in found and (review_decisions.evidence_stands(item, found[fingerprint])
                                      or excluded_again(item, found[fingerprint]))
            for fingerprint in set(value['fingerprints']) - review_decisions.prints(item))

    def excluded_before(key, row):
        """The title or the saved review says it is the wrong role, so the saved text can confirm that with no page read."""
        item = decisions.get(key) or {}
        return bool(use_browser
                    and (not judge.keep(row.get('title')) or rules.TITLE_WEAK.search(row.get('title') or '')
                         or item.get('bucket') == 'notqa'
                         or item.get('reason', '').startswith((NO_QUOTE, ROLE_OVERRIDE)))
                    and rules.strip((cache.get(row['url']) or {}).get('body') or '').strip()
                    and not row.get('closed') and row.get('bucket') != 'failed'
                    and not pending[key].get('fresh_required'))

    def needs_page(key, row, item):
        """Every job on the list has its page read once. So does a job excluded with no page read,
        unless it is the wrong role or its saved place already rules it out."""
        if (not item or item.get('bucket') == 'notqa' or row.get('closed') or row.get('state') in ('applied', 'wont')):
            return False
        saved = cache.get(row['url']) or {}
        if review_decisions.page_was_read(item):
            return places.walled(row.get('title'), saved.get('body'))
        if item.get('bucket') in SHORTLIST:
            return True
        job = dict(bodies.as_job(row['url'], saved), title=row.get('title') or '')
        job['loc'] = places.find(job, row)
        return item.get('software_qa') != 'no' and places.settle(job)[0] != 'elsewhere'

    def unchanged_closure(key, value):
        old = baseline['jobs'].get(key)
        return bool(old and old.get('closed') == value['closed'])

    changed = {key for key, value in current.items() if baseline['jobs'].get(key) != value
               and not (unchanged_closure(key, value) and reviewed_as_saved(key, value))}
    forced = {scan_agent_state.identity(u) for u in urls or ()} & rows.keys() if recheck else set()
    changed.update(forced)
    forced.update(k for k, item in pending.items() if item.get('recheck'))
    settled = {key for key, row in rows.items()
               if row.get('state') in ('applied', 'wont')
               or (key not in forced and current[key]['closed'] == [True] and row.get('closure_evidence')
                   and (key not in changed or baseline['jobs'].get(key, {}).get('closed') == [False]))}
    # A job queued before, whose saved review answers for the text on disk, needs no second review.
    answered_since = {key for key, item in pending.items()
                      if item.get('status') == 'pending' and item.get('reason') == AWAITING
                      and not item.get('recheck') and not item.get('fresh_required')
                      and key in rows and key not in changed and current[key]['closed'] == [False]
                      and not expired(decisions.get(key)) and reviewed_as_saved(key, current[key])}
    pending = {key: item for key, item in pending.items() if key not in settled | answered_since}
    learned = False
    for key, value in current.items():
        if key not in changed and decisions.get(key) and reviewed_as_saved(key, value):
            learned |= review_decisions.record(decisions, key, value['fingerprints'])
    if learned:
        storage.write_json(review_decisions.F, decisions, indent=1)
    queueing = baseline.get('mode') != 'replay_today' and not urls
    reviewed = {fingerprint: (key, item) for key, item in decisions.items()
                if item.get('bucket') in review_decisions.BUCKETS and not expired(item)
                for fingerprint in review_decisions.prints(item)}
    reposts = False
    # Existing automated reviews expire when the shared skill/policy changes.
    for key, row in rows.items():
        previous = decisions.get(review_decisions.identity(row['url'])) or {}
        # A positive review that no longer answers for the saved text is read again, never left flagged.
        if (queueing and key not in pending and previous.get('bucket') in SHORTLIST and not row.get('state')
                and current[key]['closed'] == [False] and scanned.get(key)
                and not reviewed_as_saved(key, current[key])):
            changed.add(key)
        # An exclusion the old quote check turned down is judged once by the current check.
        if (queueing and previous.get('reason', '').startswith(NO_QUOTE)
                and previous.get('quote_rule') != QUOTE_RULE and not row.get('closed')):
            changed.add(key)
            forced.add(key)
        # A role the removed rule put back on the list is judged once more, from its saved text when that is enough.
        if queueing and previous.get('reason') == ROLE_OVERRIDE and not row.get('closed'):
            changed.add(key)
            forced.add(key)
        if (queueing and not previous and key not in pending and key not in settled and texts.get(key)
                and reuse_for_repost(key, row, texts[key], reviewed, rows, audit_root)):
            changed.discard(key)
            reposts = True
            continue
        if queueing and use_browser and key not in settled and needs_page(key, row, previous):
            changed.add(key)
            forced.add(key)
        if (key not in pending and not decisions.get(review_decisions.identity(row['url']))
                and (row.get('source_section') or (baseline.get('mode') != 'replay_today'
                     and not row.get('state') and False in current[key]['closed']))):
            changed.add(key)
        for url in row.get('variants', ()):
            other = scan_agent_state.identity(url)
            if other not in rows and other in pending:
                pending[key] = {**pending.pop(other), **pending.get(key, {})}
                changed.add(key)
    if reposts:
        decisions = review_decisions.load()
    for url, item in decisions.items():
        key = scan_agent_state.identity(url)
        if key in rows and expired(item):
            changed.add(key)
    for key in sorted(changed - settled):
        pending[key] = {**pending.get(key, {'queued': runlog.now()}), 'url': rows[key]['url'], 'status': 'pending',
                        'reason': AWAITING}
    for key, item in pending.items():
        if key in rows:
            if key in forced:
                item['recheck'] = True
            item['row'] = {field: value for field, value in rows[key].items()
                           if field in ('url', 'title', 'company', 'loc', 'first_seen', 'bucket',
                                        'hard', 'soft', 'closed', 'pay', 'posted', 'alt_url', 'source_section')}
            item['row']['soft'] = list(dict.fromkeys(reason for reason in item['row']['soft']
                                                     if not re.match(r'\S+ check pending:', reason)))
            item['row']['sources'] = sorted(rows[key].get('sources') or {'google'})
    scan_agent_state.save(pending)
    counts = Counter({name: 0 for name in ('reviewed', 'confirmed', 'corrected', 'archived', 'recovered',
                                         'shortlisted', 'cached', 'failed', 'timed_out', 'manual_or_missing',
                                         'no_page_read')})
    results = []
    requested = {scan_agent_state.identity(url) for url in urls or ()}
    targets = [key for key in pending if not requested or key in requested]
    aggregator = getattr(report, 'is_jobgether', lambda _row: False)
    # A job nobody has reviewed goes before a second look at a reviewed one, newest first.
    targets.sort(key=lambda key: (rows.get(key) or {}).get('first_seen') or '', reverse=True)
    targets.sort(key=lambda key: (bool((rows.get(key) or {}).get('hard')), aggregator(rows.get(key) or pending[key].get('row') or
                                             {'url': pending[key]['url'], 'company': ''}),
                                  key in decisions,
                                  pending[key].get('browser_attempts', 0),
                                  bool((rows.get(key) or {}).get('closed'))))
    waiting = sorted(targets, key=lambda key: pending[key].get('last_browser_attempt') or pending[key].get('queued', ''))
    targets = share_with_waiting(targets, waiting)
    no_page = {key for key in targets if key in rows and excluded_before(key, rows[key])}
    targets = fill_page_gaps(targets, no_page)
    if worker is None:
        reader = browser_reader.Reader(audit_root / "browser-reader", maximum=browser_limit)
        reader.hybrid = hybrid
    browser_attempts = 0
    model, effort, paused_reason = MODEL, EFFORT, ''
    ahead, pool = {}, ThreadPoolExecutor(max_workers=AHEAD)
    shots, shot_keys = {}, {}

    def open_row(key):
        row = rows.get(key)
        return row if row and row.get('state') not in ('applied', 'wont') else None

    def page_ahead(position):
        """Chrome loads the page of this job, then of the next job that needs one, while other steps run."""
        if not use_browser or browser_limit != math.inf:
            return
        pages = (key for key in todo[position:] if open_row(key) and key in pending and key not in no_page)
        for key in itertools.islice(pages, 1 if todo[position] in no_page else 2):
            browser_reader.ask_ahead(rows[key])

    def saved_text_review(row, folder):
        excluded = exclusion_from_saved_text(lambda: prepare_source(row, cache, shared), folder, shared)
        if not excluded and browser_limit == math.inf:
            browser_reader.ask_ahead(row)
        return excluded

    failed = set()

    def keep_failure(key, audit):
        failed.add(key)
        storage.write_json(audit / 'failure.json', pending[key], indent=2)
        row = use_browser and browser_limit == math.inf and rows.get(key)
        if row:
            request_shot(row, audit, shots, shot_keys)

    def review_ahead(position):
        for later in todo[position:][:AHEAD]:
            later_row = open_row(later)
            if later in pending and later not in ahead and later_row and excluded_before(later, later_row):
                folder = audit_root / hashlib.sha256(later.encode()).hexdigest()[:16]
                folder.mkdir(parents=True, exist_ok=True)
                ahead[later] = pool.submit(saved_text_review, later_row, folder)

    todo, tried_again = targets[:limit], set()

    def once_more(key, row):
        """A page that did not open gets a second read at the end of the run, before it waits for a person."""
        if not use_browser or browser_limit != math.inf or key in tried_again or pending[key].get('status') != 'needs_browser':
            return False
        tried_again.add(key)
        todo.append(key)
        browser_reader.read_again(row)
        if worker is None:
            reader.cache.pop(row['url'], None)
        return True

    for number, key in enumerate(todo, 1):
        if stop_at and time.monotonic() >= stop_at:
            break
        if key not in pending:
            continue
        row = rows.get(key)
        if row is None:
            pending[key].update(status='missing_source', reason='Source row unavailable; retained for recovery')
            scan_agent_state.save(pending)
            counts['failed'] += 1
            continue
        if row.get('state') in ('applied', 'wont'):
            pending.pop(key)
            scan_agent_state.save(pending)
            counts['manual_or_missing'] += 1
            continue
        url = row['url']
        row['remote'] = (cache.get(url) or {}).get('remote')
        audit = audit_root / hashlib.sha256(key.encode()).hexdigest()[:16]
        audit.mkdir(parents=True, exist_ok=True)
        if key in tried_again and number > len(targets[:limit]):
            # The first try is in the counts and in the failure list already. This try replaces it.
            counts['failed'] -= 1
            failed.discard(key)
            (audit / 'failure.json').unlink(missing_ok=True)
        before = script_verdict(row, cache)
        storage.write_json(audit / 'script-verdict.json', before, indent=2)
        source = {}
        try:
            options = dict(force=key in forced, version=version, compatible_versions=sorted(compatible_versions))
            saved_text = excluded_before(key, row)
            started = time.monotonic()
            if use_browser:
                source = {'access_status': 'unread'}
                budget_exhausted = (browser_attempts >= browser_limit if worker is not None
                                    else reader.used >= browser_limit and url not in reader.cache)
                if budget_exhausted:
                    raise ValueError('Browser retry budget reached; retained for the next daily run.')
                browser_attempts += 1
                pending[key]['browser_attempts'] = pending[key].get('browser_attempts', 0) + 1
                pending[key]['last_browser_attempt'] = runlog.now()
                scan_agent_state.save(pending)
                # Only a read where Chrome showed the page counts. A run with no Chrome session reads nothing.
                options['tries'] = pending[key].get('no_full_posting', 0) + 1
            excluded = None
            save_shots(shots, wait=False)
            review_ahead(number - 1)
            page_ahead(number - 1)
            if saved_text:
                excluded, saved_text = ahead.pop(key).result(), False
            if excluded:
                assessed, model, effort = excluded, MODEL, EFFORT
            elif worker is not None:
                posting = {name: row[name] for name in ('url', 'title', 'company', 'loc', 'src',
                                                         'alt_url', 'closed', 'bucket', 'remote') if name in row}
                assessed = worker.request({'mode': 'confirm', 'row': posting, 'audit': str(audit),
                                           'hybrid': hybrid, 'options': options, 'saved_text': saved_text})
                model, effort = assessed['model'], assessed['effort']
            else:
                if use_browser:
                    candidates = [rows[k] for k in todo[number:] if k in rows and k in pending
                                  and rows[k].get('state') not in ('applied', 'wont')]

                    def read_source():
                        return browser_source(row, audit, reader=reader, candidates=candidates)
                else:
                    def read_source():
                        return prepare_source(row, cache, shared,
                                              require_fresh=pending[key].get('fresh_required', False))
                assessed = assess_posting(row, audit, shared, read_source, hybrid=hybrid, **options,
                                          saved_source=(lambda: prepare_source(row, cache, shared))
                                          if saved_text else None)
                model, effort = MODEL, EFFORT
            if 'pause' in assessed:
                raise ClassifierLimit(assessed['pause'])
            if 'error' in assessed:
                source['access_status'] = assessed['access_status'] or source.get('access_status')
                source['no_chrome'] = assessed.get('no_chrome')
                if assessed.get('no_full_posting'):
                    pending[key]['no_full_posting'] = pending[key].get('no_full_posting', 0) + 1
                raise ValueError(assessed['error'])
            source, value = assessed['source'], assessed['value']
            assessed_at = time.monotonic()
            if value is None:
                review_decisions.accept(url, scanned.get(key, ()))
                pending.pop(key)
                scan_agent_state.save(pending)
                counts['cached'] += 1
                continue
            job = source['job']
            # Recheck manual decisions and source freshness after the model returns.
            latest_row = next((r for r in report.load(review_sources=True, salary=False)
                               if url == r['url'] or url in r.get('variants', ())), None)
            if latest_row is None:
                raise ValueError('Source row disappeared during review; retained for recovery.')
            if latest_row.get('state') in ('applied', 'wont'):
                pending.pop(key)
                scan_agent_state.save(pending)
                counts['manual_or_missing'] += 1
                continue
            latest = bodies.load().get(url)
            original = cache.get(url)
            if (review_decisions.fingerprint(bodies.as_job(url, latest or {}))
                    != review_decisions.fingerprint(bodies.as_job(url, original or {}))
                    or bool(latest_row.get('closed')) != bool(row.get('closed'))):
                raise ValueError('Posting changed during the agent check; retry with current content.')
            fields = json.loads((SKILL / 'schema.json').read_text())['required']
            decision = {field: value[field] for field in fields}
            decision.update(evidence=value['evidence'], model=value.get('model', MODEL), reasoning_effort=value.get('effort', EFFORT),
                            usage=value.get('usage'), seconds=value.get('seconds'), quote_rule=QUOTE_RULE)
            decision.update(place_rules=places.VERSION, market=places.market(job, value))
            if value.get('placed_by'):
                decision['placed_by'] = value['placed_by']
            if use_browser:
                decision.update(reader=source.get('reader'), read_at=source.get('read_at'),
                                location_page_checked=source.get('reader') != SAVED_TEXT)
            if decision['bucket'] == 'closed':
                decision['closure_evidence'] = source.get('closure_evidence')
            outcome = persist(url, row, job, decision, audit,
                                          rebuild=False, review_version=version)
            covered = outcome.pop('aliases', ())
            pending.pop(key)
            if outcome['status'] == 'routed':
                # The review is saved for these other spellings of the link too.
                for other in [k for k in pending if k in rows and rows[k]['url'] in covered]:
                    pending.pop(other)
                    (audit_root / hashlib.sha256(other.encode()).hexdigest()[:16] / 'failure.json').unlink(missing_ok=True)
                    counts['failed'] -= other in failed
                    counts['cached'] += 1
            scan_agent_state.save(pending)
            counts['reviewed'] += 1
            counts['corrected' if before['bucket'] != decision['bucket'] else 'confirmed'] += 1
            counts['archived' if decision['bucket'] in ARCHIVE else 'shortlisted'] += 1
            counts['no_page_read'] += source.get('reader') == SAVED_TEXT
            if before['previous_state'] == 'luna_filtered' and decision['bucket'] in SHORTLIST:
                counts['recovered'] += 1
            results.append({'url': url, 'script_bucket': before['bucket'], 'bucket': decision['bucket'],
                            'category': value['category'], 'reason': value['reason'],
                            'seconds': value['seconds'], 'usage': value.get('usage'), **outcome,
                            'read_and_model_seconds': round(assessed_at - started, 1),
                            'save_seconds': round(time.monotonic() - assessed_at, 1)})
            storage.write_json(audit / 'routing.json', results[-1], indent=2)
            print(f'{number}: {value["category"]}: {url}', flush=True)
        except ClassifierLimit as error:
            paused_reason = 'Review paused: ' + str(error)[:360]
            for left in todo[number - 1:]:
                if left in pending:
                    pending[left].update(status='paused', reason=paused_reason)
            scan_agent_state.save(pending)
            counts['failed'] += 1
            print(paused_reason, flush=True)
            break
        except TimeoutError as error:
            reason = (f'Posting review timed out after {worker.seconds} seconds.' if worker is not None
                      else str(error) or 'Posting review timed out.')
            pending[key].update(status='pending', reason=reason, audit=str(audit))
            scan_agent_state.save(pending)
            counts['failed'] += 1
            counts['timed_out'] += 1
            keep_failure(key, audit)
            print(f'{number}: pending: {url}: {reason}', flush=True)
        except (OSError, ValueError, KeyError, TypeError, StopIteration, subprocess.SubprocessError) as error:
            pending[key].update(url=url, status='needs_browser' if source.get('access_status') in ('unread', 'partial')
                                else 'failed', reason=str(error)[:400], audit=str(audit))
            scan_agent_state.save(pending)
            if not source.get('no_chrome') and once_more(key, row):
                print(f'{number}: page not read, one more try at the end: {url}', flush=True)
            counts['failed'] += 1
            keep_failure(key, audit)
            print(f'{number}: pending: {url}: {str(error)[:160]}', flush=True)
    pool.shutdown(wait=False, cancel_futures=True)
    save_shots(shots)
    try:
        failure_page = failure_list.write(path.parent)
    except OSError as error:
        failure_page = None
        print(f'Could not write the failure list: {error}', file=sys.stderr, flush=True)
    through = counts['reviewed'] + counts['cached'] + counts['manual_or_missing']
    step_failed = bool(paused_reason) or counts['failed'] >= max(3, through + 1)
    summary = {'model': model, 'reasoning_effort': effort, 'signature': version,
               **counts, 'pending': len(pending), 'step_failed': step_failed,
               'audit': str(audit_root), 'failure_list': str(failure_page or ''), 'results': results}
    storage.write_json(path.parent / 'summary.json', summary, indent=2)
    runlog.record('agent_check', ok=not step_failed, **{k: v for k, v in summary.items() if k != 'results'},
                  why=paused_reason or (f'{len(pending)} job(s) awaiting agent review' if pending else ''))
    return summary


USAGE_LIMIT = re.compile(r"\bhit your .{0,40}limit|usage limit|rate.limit(?:ed| reached| exceeded)", re.I)


def invoke(choice, prompt, *, usage=None):
    provider = choice["provider"]
    binary = os.environ.get(provider.upper() + "_BIN") or provider
    model = ["--model", choice["model"]] if choice["model"] else []
    with tempfile.TemporaryDirectory() as scratch:
        output = Path(scratch) / "answer"
        if provider == "codex":
            command = [binary, "-a", "never", "exec", "--ephemeral", "--skip-git-repo-check",
                       "--sandbox", "read-only", *model, "-o", str(output),
                       "--disable", "shell_tool", "-c", 'web_search="disabled"']
            if usage is not None:
                command += ["--json"]
            command += ["-"]
        else:
            command = [binary, "--print", "--no-session-persistence", *model,
                       "--no-chrome", "--tools", "", "--strict-mcp-config",
                       "--mcp-config", '{"mcpServers":{}}']
            if usage is not None:
                command += ["--output-format", "json"]
        result = subprocess.run(command, input=prompt, cwd=scratch, text=True, stderr=subprocess.PIPE,
                                stdout=subprocess.PIPE, timeout=200, check=True)
        if provider == "codex":
            if usage is not None:
                for line in result.stdout.splitlines():
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if event.get("type") == "turn.completed" and event.get("usage"):
                        usage.append(event["usage"])
            return output.read_text().strip()
        if usage is not None:
            response = json.loads(result.stdout)
            if response.get("usage"):
                usage.append(response["usage"])
            if response.get("is_error"):
                raise ValueError(response.get("result") or "Claude review failed")
            return response["result"].strip()
        return result.stdout.strip()


def read_object(text):
    lines = text.strip().splitlines()
    if len(lines) >= 3 and lines[0] in ("```json", "```") and lines[-1] == "```":
        text = "\n".join(lines[1:-1])
    result = json.loads(text)
    if not isinstance(result, dict):
        raise ValueError("Expected a JSON object")
    return result


def ask(choice, prompt, invoke_agent):
    """One JSON answer from the review model. A usage limit raises ClassifierLimit."""
    try:
        text = invoke_agent(choice, prompt)
    except subprocess.CalledProcessError as error:
        # The Codex log repeats the posting, so only its last lines name the failure.
        said = f'{(error.stdout or "")[-500:]}\n{(error.stderr or "")[-500:]}'
        if USAGE_LIMIT.search(said):
            raise ClassifierLimit(f'{choice["provider"]} reached its usage limit') from error
        print(said.strip(), file=sys.stderr)
        raise
    try:
        return read_object(text)
    except ValueError as error:
        if len(text) < 300 and USAGE_LIMIT.search(text):
            raise ClassifierLimit(f'{choice["provider"]} reached its usage limit') from error
        raise


def other_choice(choice):
    """The other review CLI, or None when it is not installed."""
    other, model = (('codex', CODEX_MODEL) if choice['provider'] == 'claude'
                    else ('claude', CLAUDE_MODELS['haiku']))
    installed = shutil.which(os.environ.get(other.upper() + '_BIN') or other)
    return {'provider': other, 'model': model} if installed else None


def fallback_posting(request, invoke_agent=invoke):
    from page_read import read, Unavailable

    job = request['job']
    try:
        if not job['body'].strip():
            page = read(request['read_url'])
            if page.get('error') or not (page.get('body') or '').strip():
                raise ValueError('No readable posting')
            job['body'] = page['body']
        answer = ask(request['choice'], INSTRUCTIONS + json.dumps(
            {'search': request['context'], 'posting': job}, ensure_ascii=False), invoke_agent)
        bucket, reason, quote = (answer[k] for k in ('bucket', 'reason', 'quote'))
        if bucket not in BUCKETS or not isinstance(reason, str) or not reason.strip():
            raise ValueError('Unsupported classification')
        if not isinstance(quote, str) or not quote.strip() or quote not in job['body']:
            return {'error': 'Unsupported quotation', 'failure': 'unsupported_quote'}
        if bucket == 'country' and not re.search(
                r'\b(?:must|require[ds]?|restricted|only|reside|within|limited to|exclusively|cannot hire)\b',
                quote, re.I):
            bucket, reason = 'check', 'Confirm hiring geography. No explicit restriction in the quoted text.'
        return {'decision': dict(bucket=bucket, reason=reason, quote=quote)}
    except chrome_bridge.Unavailable as error:
        return {'pause': f'Chrome stopped. Remaining reviews stay pending: {error}'}
    except ClassifierLimit as error:
        return {'limit': True, 'pause': f'Review paused. Remaining reviews stay pending: {error}'}
    except (FileNotFoundError, subprocess.CalledProcessError) as error:
        return {'pause': f'Provider failed. Remaining reviews stay pending: {error}'}
    except (Unavailable, ValueError, KeyError, TypeError, OSError, subprocess.TimeoutExpired) as error:
        return {'error': str(error)}


def review(*, invoke_agent=None):
    if invoke_agent is not None:
        return review_queue(lambda request: fallback_posting(request, invoke_agent), switch=False)
    with LinkWorker(Path(__file__).resolve(), seconds=REVIEW_TIMEOUT_SECONDS) as worker:
        return review_queue(worker.request)


def review_queue(assess, *, switch=True):
    """Review every open posting. With switch, a usage limit moves the run to the other CLI once."""
    import report
    choice = settings()
    preferences = (config.ME / "preferences.md").read_text()
    context = {"preferences": preferences, "role": config.TARGET_LABEL,
               "eligible_locations": config.S.HOME_PLACES}
    cache = bodies.load()
    results = json.loads(REVIEWS.read_text()) if REVIEWS.exists() else {}
    queue = []
    pending = reviewed = timed_out = failed = 0
    paused = ''
    for row in report.load(include_reviews=False):
        url = row["url"]
        if row["bucket"] in ("handled", "closed", "reported"):
            continue
        job = {"url": url, "title": row["title"], "location": row.get("loc") or "",
               "body": (cache.get(url) or {}).get("body") or ""}
        fingerprint = hashlib.sha256(json.dumps([INSTRUCTIONS, choice, context, job],
                                                sort_keys=True).encode()).hexdigest()
        previous = results.get(url, {})
        if previous.get("fingerprint") == fingerprint and previous.get("bucket"):
            continue
        queue.append((url, row.get("alt_url") or url, job, fingerprint))
        results[url] = {"pending": True, "fingerprint": fingerprint}
    if queue:
        storage.write_json(REVIEWS, results)
    agent = choice
    for number, (url, read_url, job, fingerprint) in enumerate(queue):
        try:
            request = {'mode': 'fallback', 'read_url': read_url, 'job': job, 'context': context}
            reply = assess({**request, 'choice': agent})
            other = other_choice(agent) if switch and reply.get('limit') else None
            if other:
                print(f'{agent["provider"]} reached its usage limit. Reviewing with {other["provider"]}.',
                      file=sys.stderr)
                agent, switch = other, False
                reply = assess({**request, 'choice': agent})
            if 'pause' in reply:
                pending += len(queue) - number
                paused = reply['pause']
                print(paused, file=sys.stderr)
                break
            if 'error' in reply:
                if 'failure' in reply:
                    results[url]['failure'] = reply['failure']
                raise ValueError(reply['error'])
            results[url] = {**reply['decision'], 'fingerprint': fingerprint}
            reviewed += 1
        except TimeoutError:
            pending += 1
            failed += 1
            timed_out += 1
            reason = f'Posting review timed out after {REVIEW_TIMEOUT_SECONDS} seconds.'
            results[url].update(failure='timeout', reason=reason)
            print(f'Review pending for {url}: {reason}', file=sys.stderr)
        except (ValueError, KeyError, TypeError, OSError, subprocess.TimeoutExpired) as exc:
            pending += 1
            failed += 1
            print(f"Review pending for {url}: {type(exc).__name__}", file=sys.stderr)
        storage.write_json(REVIEWS, results)
    # The same rule as the agent review: a few failed reviews wait for the next run and do not fail the step.
    step_failed = bool(paused) or failed >= max(3, reviewed + 1)
    why = paused or (f'{pending} job(s) awaiting review' if pending else '')
    runlog.record("review", ok=not step_failed, reviewed=reviewed, pending=pending, timed_out=timed_out,
                  **({"why": why} if why else {}))
    return int(step_failed)


def review_in_worker(request):
    return confirm_in_worker(request) if request['mode'] == 'confirm' else fallback_posting(request)


def check_main(args):
    if not LAUNCHER.is_file():
        sys.exit(f'job-classify skill not found at {SKILL}. Set CLASSIFY_SKILL, or run scan_agent.py review.')
    try:
        if args.snapshot:
            result = snapshot(args.snapshot)
        else:
            with LOCK.open('a+') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                path = today_snapshot(config.STATE / 'work' / 'agent-checks' /
                        datetime.now().strftime('replay-%Y%m%d-%H%M%S-%f') / 'before.json') if args.today else args.since
                browser_limit = math.inf if args.browser_limit is None else max(0, args.browser_limit)
                with LinkWorker(Path(__file__).resolve(), seconds=REVIEW_TIMEOUT_SECONDS,
                                prepare=chrome_bridge.keep_pages if browser_limit else None) as worker:
                    result = run(path, use_browser=True, limit=args.limit, urls=args.url, worker=worker,
                                 browser_limit=browser_limit,
                                 stop_at=time.monotonic() + args.budget if args.budget else None)
                import contextlib
                import io
                import report
                with contextlib.redirect_stdout(io.StringIO()):
                    report.main()
        print(json.dumps({k: v for k, v in result.items() if k != 'results'}, ensure_ascii=False))
        return 1 if result.get('step_failed') else 0
    except (OSError, ValueError, KeyError, TypeError) as error:
        runlog.record('agent_check', ok=False, why=str(error)[:400])
        print(json.dumps({'status': 'error', 'error': str(error)}))
        return 1


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "job":
        import scan_review
        return scan_review.main(argv[1:])
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", nargs="?", choices=["setup", "provider", "review"])
    parser.add_argument("--provider", choices=PROVIDERS)
    parser.add_argument("--model", default="")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--snapshot', type=Path, help='Capture source inventory before scripts run')
    mode.add_argument('--since', type=Path, help='Review changes and retry pending jobs')
    mode.add_argument('--today', action='store_true', help='Recheck postings first seen today from saved scan results')
    parser.add_argument('--limit', type=int, help='Process at most this many pending jobs, retaining the rest')
    parser.add_argument('--url', action='append', help='Retry only this pending posting')
    parser.add_argument('--browser-limit', type=int,
                        help='Optional maximum Chrome fallbacks; unlimited when omitted')
    parser.add_argument('--budget', type=int, default=3000, metavar='SECONDS',
                        help='Start no new review after this time, so the step ends inside its deadline')
    args = parser.parse_args(argv)
    checking = bool(args.snapshot or args.since or args.today)
    if checking == bool(args.action):
        parser.error("give one action (setup, provider, review) or one of --snapshot, --since, --today")
    if checking:
        return check_main(args)
    if args.action == "setup":
        if args.provider:
            choice = {"provider": args.provider, "model": args.model.strip()}
        elif sys.stdin.isatty():
            provider = input("Scanner provider (claude or codex): ").strip().lower()
            if provider not in PROVIDERS:
                raise ValueError("Choose claude or codex.")
            choice = {"provider": provider, "model": input("Model ID (Enter for CLI default): ").strip()}
        else:
            choice = settings()
        storage.write_json(SETTINGS, choice, indent=2)
    elif args.action == "provider":
        print(settings()["provider"])
    else:
        with (config.STATE / ".posting-review.lock").open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return review()


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ['--link-worker']:
            sys.modules.setdefault('scan_agent', sys.modules[__name__])
            serve_links(review_in_worker)
        else:
            sys.exit(main())
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
