"""Read public postings first. Rules can promote a job but cannot reject one."""
import re
from urllib.parse import urlsplit
import config
import rules
import runlog
import storage
from posting_url import posting_url

INCOMPLETE = re.compile(
    r'access denied|verify (?:you are|you.re) human|captcha challenge|checking your browser|'
    r'job (?:is |has )?(?:closed|expired|unavailable)|no longer (?:available|accepting|open)|'
    r'position (?:has been |is )?filled|applications closed|inscrições encerradas|'
    r'page not found|security check|\[.*?truncated\]|validThrough|vaga encerrada', re.I)


def fetch(row, audit):
    import google_scan
    url = posting_url(row['url'])
    host = urlsplit(url).hostname or ''
    if not url.startswith('https://') or not google_scan.parse(url) or host.endswith('linkedin.com'):
        return None
    try:
        status, final, page = google_scan.fetch_page(url)
        if status != 200 or final.rstrip('/') != url.rstrip('/') or not page:
            return None
        visible = rules.strip(re.sub(r'<(script|style)\b.*?</\1>', '', page, flags=re.I | re.S))
        if INCOMPLETE.search(visible):
            return None
        company = row.get('company') or host
        if len(re.findall(r'"@type"\s*:\s*"JobPosting"', page, re.I)) > 1:
            return None
        job = google_scan.from_jsonld(page, row['url'], company)
        if job:
            # Structured metadata can omit eligible locations shown to applicants.
            shown = ' '.join((visible, row.get('loc') or ''))
            scope = {m[0].casefold() for m in home_rx().finditer(shown)}
            captured = {m[0].casefold() for m in home_rx().finditer(job['loc'] + ' ' + job['body'])}
            if scope - captured or (REMOTE.search(shown) and not REMOTE.search(job['loc'] + ' ' + job['body'])):
                return None
            if re.search(r'"validThrough"\s*:\s*"[^"]+"', page, re.I):
                return None
        else:
            # Only a single, bounded article with a matching job heading.
            articles = re.findall(r'<article\b[^>]*>(.*?)</article>', page, re.I | re.S)
            headings = re.findall(r'<h1\b[^>]*>(.*?)</h1>', page, re.I | re.S)
            if len(articles) != 1 or len(headings) != 1:
                return None
            location = re.search(r'>\s*Location:\s*([^<]+)<', page, re.I)
            if not location:
                return None
            job = dict(company=company, url=row['url'], title=rules.strip(headings[0]).strip(),
                       loc=rules.strip(location[1]).strip(), body=rules.strip(articles[0]).strip())
        title = job['title'].strip()
        body = job['body'].strip()
        if (not title or len(body) < 900 or INCOMPLETE.search(body)
                or body.endswith(('...', '…')) or not job.get('loc')
                or (row.get('title') and row['title'].strip().casefold() != title.casefold())):
            return None
    except (ValueError, TypeError, AttributeError, KeyError, IndexError, OSError):
        return None
    source = dict(input_type='evidence', access_status='live', reader='Public posting',
                  job=job, read_at=runlog.now())
    storage.write_json(audit / 'public-source.json', source, indent=2)
    return source


REMOTE = re.compile(r'\b(?:remote|remotely|remoto|remota|home office)\b', re.I)
GATES = re.compile(r'\b(?:citizen\w*|clearance|visa|resid\w*|hybrid|híbrido|on[ -]?site|in.office|office attendance|'
                   r'relocat\w*|sponsor\w*|authori[sz]\w*|must (?:live|work|be)|only (?:hire|open|eligible|candidates|applicants|available)|(?:US|UK|Canada|States|residents?|applicants?|candidates?)[- ]only|manufacturing|physical|'
                   r'clinical|hardware|linguistic|supplier|food safety|travel required|security vetting)\b', re.I)


def role_rx():
    return rules.TITLE_RELEVANT


def tools_rx():
    return rules.PHYSICAL_SOFTWARE_BODY


def home_rx():
    places = '|'.join(p for p in (
        getattr(config.S, 'HOME_PLACES', ''),
        getattr(config.S, 'NEW_SCOPE_PLACES', ''),
        getattr(config.S, 'REMOTE_REGIONS', ''),
        'worldwide|anywhere|global') if p)
    return re.compile(r'\b(?:' + places + r')\b', re.I) if places else re.compile(r'(?!)')


def shortlist(source, shared):
    if source.get('access_status') != 'live':
        return None
    job = source['job']
    title, loc, body = (job.get(k) or '' for k in ('title','loc','body'))
    text = ' '.join((title, loc, body))
    tools = tools_rx()
    if (not role_rx().search(title) or (tools.pattern != '(?!)' and not tools.search(body)) or GATES.search(text)
            or len(body) < 900 or INCOMPLETE.search(body)):
        return None
    remote = REMOTE.search(loc) or re.search(r'\b(?:fully|100%|work) remote\b', body, re.I)
    if not remote or not loc:
        return None
    if not home_rx().search(loc):
        return None
    senior = bool(rules.TITLE_OK.search(title))
    junior = bool(rules.BELOW_LEVEL.search(title))
    bucket = 'clean' if senior else 'level' if junior else 'check'
    reason = (f'Remote {config.ROLE_NOUN} in accepted geography. Verify seniority.' if bucket == 'check' else
              f'Remote {config.ROLE_NOUN} in accepted geography.')
    registry = shared.evidence_registry(job)
    ids = []
    body_pattern = REMOTE if not REMOTE.search(loc) else (tools if tools.pattern != '(?!)' else role_rx())
    for field, pattern in [('title', role_rx()), ('loc', re.compile('.')), ('body', body_pattern)]:
        key = next((k for k,v in registry.items() if v['field']==field and pattern.search(v['text'])), None)
        if not key:
            return None
        ids.append(key)
    decision = dict(bucket=bucket, access_status='live', location_eligible='yes',
                    software_qa='yes', arrangement='remote', legal_restriction=False, reason=reason, evidence_ids=ids)
    shared.validate(decision, source)
    return dict(decision, category={'clean':'Strong matches','check':'Worth a glance','level':'Backup opportunities'}[bucket],
                evidence=shared.resolve_evidence(decision, source), model='rules', effort='none', seconds=0, usage={})


def confirm_metadata(row, page, folder):
    if not page.get('verified_navigation') or page.get('http_status') != 200:
        return None
    text = ' '.join(page['body'].split())
    if len(text) < 900 or INCOMPLETE.search(text):
        return None
    audit = folder / str(page['id'])
    audit.mkdir(exist_ok=True)
    source = fetch(row, audit)
    if not source:
        return None
    job = source['job']
    if not all(' '.join(job[k].split()) in text for k in ('title', 'loc', 'body')):
        return None
    return dict(id=page['id'], readable=True, title=job['title'], loc=job['loc'])
