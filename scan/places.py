"""Where a job is, and whether that place settles it, with no model call.

A posting names its place in the board's own field, or in a fixed spot of the
posting page. A job that names a place abroad and offers no remote work is a
wrong location. A job marked remote in a place you can work from is valid.
Only what these rules leave open goes to the model or stays "Location unclear".
"""
import re
from urllib.parse import urlsplit

import config
import rules

# The posting names a place on your list and also restricts hiring. Only you can settle that.
DISPUTED = 'Hiring scope may include an eligible location. Check the restriction.'
REMOTE, OFFICE = 'Remote', 'Hybrid'
names_place = rules.names_place
_REMOTE_WORD, _OFFICE_WORD = rules.REMOTE_WORD, rules.OFFICE_WORD
REMOTE_LABEL = re.compile(r'\b(?:' + _REMOTE_WORD + r')\b', re.I)
OFFICE_LABEL = re.compile(r'\b(?:' + _OFFICE_WORD + r')\b', re.I)
# "Remote sensing" and a remote office of the employer say nothing about the work arrangement.
_OTHER_REMOTE = re.compile(
    r"\b(?:no|not|non|isn't|without|cannot be|nor)[ -](?:a |an |fully |currently |eligible for |available for |possible )*remot\w*"
    r'|\bremote(?:ly)?[ -](?:sens\w+|control\w*|desktop\w*|server\w*|device\w*|deployment\w*|monitor\w*|diagnos\w*|operat\w+'
    r'|pilot\w*|access\w*|system\w*|debug\w*|software update\w*|field|location\w*|site\w*|area\w*|test site\w*|vehicle\w*|machine\w*|repositor\w*|host\w*|procedure\w*|api\w*)\b', re.I)
REMOTE_TEXT = re.compile(
    r'\b(?:remote|remotely|remot[oa]s?|home[ -]office|teletrabalho|teletrabajo|(?:work|working|works) (?:from|at) home|wfh|telecommut\w*|telework\w*'
    r'|from anywhere|anywhere in|location[- ]agnostic|distributed (?:team|company|workforce)|trabalh\w+ de casa)\b', re.I)
# "Work from the European Union region is required" hires in a whole region you can work in.
REGION_WORK = (re.compile(
    r'\b(?:work(?:ing)? (?:from|in|within)|(?:based|located|residing|living) (?:in|within|anywhere in)|reside in'
    r'|(?:candidates|applicants) (?:from|in|based in|across)|hir(?:e|ing) (?:in|across))\b[^.\n]{0,40}\b(?:'
    + rules.REMOTE_REGIONS + r')\b', re.I) if rules.REMOTE_REGIONS else rules.NEVER)

_LOCKS = (
    r'\b(?:must|need(?:s)? to|required to|have to)\b[^.\n]{0,40}\b(?:live|reside|be (?:\w+ )?(?:based|located|a resident|resident))\b[^.\n]{0,40}?',
    r'\b(?:residents?|citizens?|candidates?|applicants?|people|hiring|open) (?:only )?(?:of|in|from|to|based in|located in|living in|residing in)\b[^.\n]{0,40}?',
    r'\b(?:authori[sz]\w*|eligible|eligibility|right|permit|visa|legally able) (?:to work|for work)?[^.\n]{0,30}\b(?:in|for)\b[^.\n]{0,20}?',
    r'\b(?:residir|residente|residência|residencia|radicad[oa]|viver|vivir|morar|autorizaci[oó]n|permiso)\b[^.\n]{0,40}?',
)
_ONLY = r'[^.\n]{0,30}\b(?:only|exclusively|solamente|únicamente|somente|apenas)\b'


def clean(loc):
    """The location without empty separators: ", " names nothing."""
    loc = re.sub(r'\s+', ' ', loc or '').strip(' ,;/|-')
    return loc if re.search(r'[^\W\d_]', loc) else ''


def _labelled(place, arrangement):
    """Put the page's own remote or hybrid label in front of the place, as the board readers do."""
    place = clean(place)
    if OFFICE_LABEL.search(arrangement or '') and not OFFICE_LABEL.search(place):
        return clean(f'{OFFICE} / {place}')
    if REMOTE_LABEL.search(arrangement or '') and not REMOTE_LABEL.search(place):
        return clean(f'{REMOTE} / {place}')
    return place


def _first(pattern, text, flags=re.I):
    match = re.search(pattern, text, flags)
    return match[1].strip() if match else ''


def from_page(url, title, body):
    """The place a saved posting page shows in its header or footer, or ''."""
    host = (urlsplit(url or '').hostname or '').lower()
    text = re.sub(r'[ \t\xa0]*\n\s*', '\n', body or '').strip()
    if not text:
        return ''
    if host.endswith('greenhouse.io'):
        return clean(_first(r'\A(?:(?:Back to|Volver|Voltar|Retour|Zurück)\b[^\n]*\n)?[^\n]+\n([^\n]{2,500})\n(?:Apply(?: now)?|Aplicar|Solicitar|Candidatar-se|Postuler|Bewerben)\n', text + '\n'))
    if host == 'jobs.ashbyhq.com':
        return _labelled(_first(r'\nLocation\n([^\n]+)\nEmployment Type\n', text),
                         _first(r'\nLocation Type\n([^\n]+)\n', text))
    if host == 'ats.rippling.com':
        # The footer: apply button, pay, department, one line for each place, "Share on:", apply button, legal links.
        lines = text.split('\n')
        if len(lines) < 6 or 'Rippling' not in lines[-1] or not lines[-3].endswith(':'):
            return ''
        block, button = lines[:-3], lines[-2]
        if button not in block:
            return ''
        block = block[len(block) - block[::-1].index(button):]
        block = [line for line in block if not re.search(r'\d', line)]
        return clean(' / '.join(block[1:])) if 2 <= len(block) <= 9 else ''
    if host.endswith('.myworkdayjobs.com'):
        block = re.search(r'\nlocations?\n((?:[^\n]+\n){1,8}?)(?:time type|remote type|posted on)\n', text, re.I)
        return _labelled(' / '.join(block[1].strip().split('\n')) if block else '',
                         _first(r'\nremote type\n([^\n]+)\n', text))
    if host == 'apply.workable.com':
        # Title, then the work model and department, then the place.
        header = re.search(r'\A[^\n]+\n(?:(remote|hybrid|on-?site)?[^\n]{0,80}\n)?([^\n]{2,160})\nOVERVIEW\b', text, re.I)
        return _labelled(header[2], header[1] or '') if header else ''
    if host.endswith('.teamtailor.com'):
        header = re.search(r'\n([^\n·]{2,60} · )?([^\n·]{2,120}) · ((?:fully |hybrid )?(?:remote|hybrid)[^\n]*)\n', text[:1500], re.I)
        return _labelled(header[2].title() if header[2].isupper() else header[2], header[3]) if header else ''
    if host == 'jobs.smartrecruiters.com':
        return clean(_first(r"\nShow all jobs\n[^\n]+\n([^\n]{2,120})\n(?:[^\n]{2,40}\n){0,2}I'm interested\b", text))
    if host.endswith('.gupy.io'):
        # Gupy is the job site of Brazilian employers. The header gives the work model only.
        model = _first(r'\n(?:Work model|Modelo de trabalho): ([^\n]+)\n', text)
        return _labelled('Brazil', model) if model else ''
    if host.endswith('linkedin.com'):
        header = re.search(r'\n([^\n·]{3,120}) · [^\n]*(?:ago|clicked|applicant)[^\n]*\n((?:[^\n]+\n){1,4})', text[:4000])
        return _labelled(header[1], header[2]) if header else ''
    if host.endswith('.breezy.hr'):
        header = re.search(r'\n([^\n]{3,80}?) [-–] (' + _OFFICE_WORD + '|' + _REMOTE_WORD + r')\b', text[:800], re.I)
        return _labelled(header[1], header[2]) if header else ''
    lines = text.split('\n')
    if len(lines) > 1 and len(lines[0]) > 8 and (title or '').casefold().startswith(lines[0].casefold()) and len(lines[1]) < 80:
        second = clean(lines[1])
        if rules.location_allowed(second) or rules.COUNTRY_RX.fullmatch(second) or rules.CODE_RX.search(second):
            return second
    return clean(_first(r'(?:\A|\n|\| ?)(?:Job )?(?:Location|Ubicaci[oó]n|Localiza[cç][aã]o)s? ?: ?([^\n|]{2,80}?)(?:\n| \||\. |\Z)', text))


_SCOPE = r'(?:the )?(United States|U\.S\.A?\.?|USA?|Canada|UK|United Kingdom|India|LATAM|Latin America|Brazil|Europe|EU|EMEA|APAC)'
_REMOTE_SCOPE = re.compile(
    r'\b' + _SCOPE + r'(?:[ -]based (?:fully )?remote (?:position|role|job|opportunity)| ?[-\u2013\u2014(,/] ?(?:fully )?remote\b)'
    r'|\b(?:fully )?remote(?: ?[-\u2013\u2014(,/:] ?| (?:in|within|from|across) )' + _SCOPE + r'\b', re.I)


def remote_scope(body):
    """The market a posting names next to its own word "remote", for a job whose location says only "Remote"."""
    found = [(m[1] or m[2]).strip() for m in _REMOTE_SCOPE.finditer(rules.strip(body or ''))]
    return ' / '.join(dict.fromkeys(re.sub(r'^(?:U\.?S\.?A?\.?)$', 'United States', name, flags=re.I) for name in found))


# A bot check or a sign-in wall that Chrome got in place of the posting.
WALL = re.compile(r'^\s*(?:just a moment|attention required|verify (?:you are|that you are) human|performing security verification|'
                  r'checking your browser|access denied|are you a robot|security check)', re.I)


def walled(title, body):
    """The text is a bot check, not a posting."""
    body = rules.strip(body or '').strip()
    return bool(WALL.search(title or '') or WALL.search(body))


def _tag(body):
    """The employer's own LinkedIn tag, such as #LI-Remote. More than one kind says nothing."""
    kinds = {kind.casefold().replace('-', '') for kind in re.findall(r'#LI-(Remote|Hybrid|On-?site)\b', body or '', re.I)}
    return {'remote': REMOTE, 'hybrid': OFFICE, 'onsite': OFFICE}[kinds.pop()] if len(kinds) == 1 else ''


def find(job, row=None):
    """The place of a posting page that was read: the saved one, else the one the page shows.
    The page's own remote or hybrid label goes in front of a saved place that has none."""
    saved = place_of(job, row)
    shown = from_page(job.get('url'), job.get('title'), job.get('body'))
    if not names_place(saved):
        place = shown if names_place(shown) else saved or shown
        scope = '' if names_place(place) else remote_scope(job.get('body'))
        if scope or not names_place(place):
            return clean(f'{REMOTE} / {scope}') if scope else place
        saved = place
    if OFFICE_LABEL.search(saved) or REMOTE_LABEL.search(saved):
        return saved
    row = row or {}
    for label in (shown, _tag(job.get('body')), row.get('loc') or '', REMOTE if row.get('remote') else ''):
        if OFFICE_LABEL.search(label) or REMOTE_LABEL.search(label):
            return _labelled(saved, label)
    return saved


def _named_market(loc):
    return bool(rules.COUNTRY_RX.search(loc) or rules.PLACE_RX.search(loc) or rules.CODE_RX.search(loc))


def place_of(job, row=None):
    """The place on record. An empty location in one record does not hide the other."""
    return clean(job.get('loc')) or clean((row or {}).get('loc'))


def remote_offered(job, loc, arrangement=''):
    """Any sign of remote work, so a doubt keeps the job in view."""
    text = _OTHER_REMOTE.sub(' ', rules.strip(job.get('body') or ''))
    if REGION_WORK.search(text):
        return True
    if OFFICE_LABEL.search(loc) and not REMOTE_LABEL.search(loc):
        # The posting's own label asks for an office. Only a direct offer of remote work outweighs it.
        return bool(arrangement == 'remote' or job.get('remote') or rules.REMOTE_BODY.search(text))
    return bool(arrangement == 'remote' or job.get('remote')
                or REMOTE_LABEL.search(f"{job.get('title') or ''} {loc}") or REMOTE_TEXT.search(text))


def marked_remote(job, loc, arrangement=''):
    """The posting itself marks this job remote, and no label asks for an office."""
    if OFFICE_LABEL.search(loc) or arrangement == 'onsite':
        return False
    return bool(arrangement == 'remote' or job.get('remote')
                or REMOTE_LABEL.search(f"{job.get('title') or ''} {loc}"))


def locked_to(body, names):
    """The text asks candidates to live in, or to be allowed to work in, the named place."""
    text = rules.strip(body or '')
    name = r'\b(?:' + names + r')\b'
    return bool(any(re.search(lock + name, text, re.I) for lock in _LOCKS) or re.search(name + _ONLY, text, re.I))


def settle(job, row=None, arrangement=''):
    """('valid' | 'home' | 'elsewhere' | '', the place) from fixed rules alone.

    valid: marked remote in a place on your list. home: a place where you can work,
    and no remote label, so only the arrangement is open. elsewhere: names a place abroad,
    and nothing in the posting offers remote work or hiring where you are.
    """
    loc = place_of(job, row)
    if not loc or not names_place(loc):
        return '', loc
    body = job.get('body') or ''
    # "LATAM QA Engineer" with the location "Remote - International" names its market in the title.
    anywhere = bool(rules.REMOTE_LOC.search(loc) or config.HOME.search(job.get('title') or '')) and not _named_market(loc)
    home = bool(config.HOME.search(loc)) or anywhere and marked_remote(job, loc, arrangement)
    abroad = '' if home else rules.remote_country(loc, job.get('country'))
    if (home or abroad) and marked_remote(job, loc, arrangement):
        barred = any(rx.search(rules.strip(body)) for _name, rx in rules.HARD)
        return ('' if barred or abroad and locked_to(body, rules.REMOTE_COUNTRIES[abroad]) else 'valid'), loc
    if home:
        return 'home', loc
    if rules.location_allowed(loc) or rules.EUROPE_REGION.fullmatch(loc):
        return '', loc
    if (not rules.strip(body).strip() or remote_offered(job, loc, arrangement)
            or rules.broader_hiring_evidence(body) or rules.says_anywhere(body)):
        return '', loc
    return 'elsewhere', loc


def _evidence(job, shared):
    registry = shared.evidence_registry(job)
    fields = {}
    for key, item in registry.items():
        fields.setdefault(item['field'], key)
    return [fields[field] for field in ('title', 'loc') if field in fields] or list(registry)[:1]


def decide(job, value, shared):
    """The review result after the fixed place rules. job['loc'] holds the place that find() gave.

    A review can only be moved where the page itself settles the place. Everything else stays as reviewed.
    """
    bucket = value['bucket']
    if value.get('access_status') != 'live' or bucket in ('notqa', 'onsite', 'blocked', 'closed'):
        return value
    state, loc = settle(job, None, value.get('arrangement') or '')
    shown = loc if len(loc) <= 80 else loc[:77].rstrip() + '...'
    if state == 'elsewhere' and bucket == 'check':
        change = dict(bucket='country', location_eligible='no', category='Wrong country',
                      reason=f'Located in {shown}. The posting offers no remote work.')
    elif (state == 'valid' and bucket in ('check', 'country') and value['location_eligible'] != 'yes'
          and value.get('reason') != DISPUTED):
        level = ('check' if value['software_qa'] != 'yes' else
                 'clean' if rules.TITLE_OK.search(job['title']) else
                 'level' if rules.BELOW_LEVEL.search(job['title']) else 'check')
        change = dict(bucket=level, location_eligible='yes', arrangement='remote',
                      category={'clean': 'Strong matches', 'check': 'Worth a glance', 'level': 'Backup opportunities'}[level],
                      reason=f'Remote job in {shown}, a place on your list.'
                             + (' Verify role and seniority.' if level == 'check' else ''))
    elif state == 'home' and bucket == 'check' and value['location_eligible'] != 'yes':
        change = dict(location_eligible='yes', reason=f'Located in {shown}. Check if the job is remote.')
    else:
        return value
    decision = dict(value, **change, legal_restriction=False, evidence_ids=_evidence(job, shared), placed_by='rules')
    fields = ('bucket', 'access_status', 'location_eligible', 'software_qa', 'arrangement',
              'legal_restriction', 'reason', 'evidence_ids')
    source = dict(input_type='evidence', access_status='live', job=job)
    shared.validate({field: decision[field] for field in fields}, source)
    decision['evidence'] = shared.resolve_evidence(decision, source)
    return decision
