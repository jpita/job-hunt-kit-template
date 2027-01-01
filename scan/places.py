"""Where a job is, and whether that place settles it, with no model call.

A posting names its place in the board's own field, or in a fixed spot of the
posting page. A job that names a place abroad and offers no remote work is a
wrong location. A job marked remote in a place you can work from is valid.
Only what these rules leave open goes to the model or stays "Location unclear".
"""
import re
import unicodedata
from urllib.parse import urlsplit

import config
import rules

# The posting names a place on your list and also restricts hiring. Only you can settle that.
DISPUTED = 'Hiring scope may include an eligible location. Check the restriction.'
# Raise it when a rule changes, so the saved reviews get the new rules once.
VERSION = 5
REMOTE, OFFICE = 'Remote', 'Hybrid'
names_place = rules.names_place
_REMOTE_WORD, _OFFICE_WORD = rules.REMOTE_WORD, rules.OFFICE_WORD
REMOTE_LABEL = re.compile(r'\b(?:' + _REMOTE_WORD + r')\b', re.I)
REMOTE_PLACE = re.compile(r'\b(?:' + rules.REMOTE_PLACE + r')\b', re.I)
OFFICE_LABEL = re.compile(r'\b(?:' + _OFFICE_WORD + r')\b', re.I)
# "Remote sensing" and a remote office of the employer say nothing about the work arrangement.
_OTHER_REMOTE = re.compile(
    r"\b(?:no|not|non|isn't|without|cannot be|nor)[ -](?:a |an |fully |currently |eligible for |available for |possible )*remot\w*"
    r'|\bremote(?:ly)?[ -](?:sens\w+|control\w*|desktop\w*|server\w*|device\w*|deployment\w*|monitor\w*|diagnos\w*|operat\w+'
    r'|pilot\w*|access|debug\w*|software update\w*|field|area\w*|vehicle\w*|machine\w*|repositor\w*|host\w*|procedure\w*|api\w*|workers?)\b'
    # An answer of no, a perk or a tool is not an offer of remote work.
    r'|\bremote ?/ ?(?:cloud|virtual) devices?\b'
    r'|\bremote(?: work\w*| option\w*)? (?:is|are) (?:not|un)\W?(?:an option|available|possible|offered|allowed|permitted|supported)?'
    r'|\b(?:[1-4]|one|two|three|four|a few|some)(?: \w+)? days?\b(?:(?!fully|100)[^.,\n]){0,40}\b(?:from home|home[ -]office|remote(?:ly)?|wfh)\b'
    r'|\b(?:from home|home[ -]office|remote(?:ly)?|wfh)\b[^.,\n]{0,20}\b(?:[1-4]|one|two|three|four)(?: \w+)? days?\b(?: (?:a|per|each) (?:week|month))?'
    r'|\b(?:at[- ]?)?home[ -]office[ -](?:set[ -]?up|stipend|budget|allowance|equipment|furniture|support)'
    r'|\b(?:control|access|monitor|operat|manag|connect|test|run|updat)\w*\b[^.\n]{0,40}\b(?:instruments?|devices?|machines?|servers?|systems?|equipment|units?) remotely\b'
    r'|\bdeep work\b[^.\n]{0,40}\bfrom anywhere\b'
    r'|\b(?:work from home|remote work) (?:flexibility|days?|allowance|stipend|benefit)|\bremote (?:jobs|roles|positions) that can be performed', re.I)
REMOTE_TEXT = re.compile(
    r'\b(?:remote|zdaln\w+|remotely|remot[oa]s?|home[ -]office|teletrabalho|teletrabajo|(?:work|working|works) (?:from|at) home|wfh|telecommut\w*|telework\w*'
    r'|(?:work\w*|live|based|hire|remote) (?:\w+ ){0,3}from anywhere|anywhere in|location[- ]agnostic|distributed company|trabalh\w+ de casa)\b', re.I)
# "Work from the European Union region is required" hires in a whole region you can work in.
# "As a fully remote employer" describes the company. It does not outweigh the office label of the job.
_REMOTE_COMPANY = re.compile(
    r"\b(?:an?|our) (?:fully |100% |truly )?remote(?:-first)?,?(?: [\w-]+)? (?:employer|company|organi[sz]ation)\b"
    r"|\b(?:we['’]re|we are) a (?:fully |100% |truly )?remote(?:-first)?,?(?: [\w-]+)? team\b", re.I)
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
# "Team members may live in the following locations: Mexico, El Salvador or Colombia."
_LISTED = re.compile(r'\b(?:live|reside|be (?:based|located)|hire) in (?:one of |any of )?(?:the following|these) (?:locations?|countries|states|places)\s*:?\s*([^.]{3,300})', re.I)
_MUST_LIVE = re.compile(_LOCKS[0] + r'\b(' + rules.COUNTRIES + r')\b', re.I)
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


_JOB_TYPE = re.compile(r'(?:full|part)[- ]?time|contract(?:or)?|permanent|temporary|internship', re.I)
_SMALL_WORDS = {'and', 'or', 'of', 'the', 'de', 'do', 'da', 'dos', 'del', 'la', 'el', 'di', 'remote', 'hybrid', 'office', 'any', 'in', 'on', 'site'}


# The headings above a list of other jobs.
_OTHER_JOBS = re.compile(r'^(?:similar|related|other|more|recommended|vagas? (?:similares|relacionadas)|empleos similares)\b.{0,40}$', re.I)


def _plain(text):
    """The text without accents."""
    return ''.join(c for c in unicodedata.normalize('NFD', text) if not unicodedata.combining(c))


def _words(text):
    return re.sub(r'\W+', ' ', text or '').casefold().strip()


def _place_line(line):
    """The place, when the whole line is one: "LOCATIONSan Francisco, CA" or "Singapore, SGFull-Time"."""
    line = re.sub(r'^(?:LOCATION|Location)(?=[A-Z])', '', line)
    kind = _JOB_TYPE.search(line)
    line = clean(line[:kind.start()] if kind else line)
    if len(line) > 160 or re.search(r'[.!?:]$|[“”"@]|^(?:about|join|why|contact|meet)\b', line, re.I):
        return ''
    # Words in lower case make a sentence. "Kraków, małopolskie, Polska" has a region in lower case.
    if any(word[0].islower() and word not in _SMALL_WORDS for word in re.findall(r"[^\W\d_][\w'’-]*", re.sub(r'(?<=, )[^\W\d_]+(?=, )', '', line))):
        return ''
    # "SaaS · CIO · BUDAPEST": the place is one part of the line.
    return next((part for part in line.split(' · ') if names_place(part) and known(part) and not _employer(part)), '')


_FIRM = re.compile(r'\b(?:inc|llc|ltd|limited|gmbh|corp|corporation|co|company|group|bank|airlines?|university|s\.?a|plc|holdings?|partners|'
                   r'technologies|solutions|services|systems|labs?)\b\.?', re.I)
_BESIDE_PLACE = re.compile(r'\b(?:' + _REMOTE_WORD + '|' + _OFFICE_WORD + r'|office|hq|headquarters|greater|metro|area|city|region|north|south|east|west|'
                           r'new|san|sar|only|and|or|of|the)\b', re.I)


def _employer(part):
    """A place word inside a name, such as "Bank of America" or "Air Canada"."""
    if _FIRM.search(part):
        return True
    if re.search(r'[,;/()|]| [-\u2013] ', part):
        return False
    rest = _plain(part)
    for pattern in (rules.COUNTRY_RX, rules.PLACE_RX, rules.CODE_RX, config.HOME, *(re.compile(r'\b(?:' + names + r')\b', re.I)
                                                                                for names in rules.REMOTE_COUNTRIES.values())):
        rest = pattern.sub(' ', rest)
    return bool(re.search(r'\w', _BESIDE_PLACE.sub(' ', rest)))


def beside_title(title, body):
    """The place on one of the lines right below the title of the job, for a site with no rules of its own.
    A title far below the first one belongs to the list of similar jobs."""
    wanted, lines, read = _words((title or '').split(' | ')[0]), body.split('\n'), None
    if len(wanted) < 4:
        return ''
    for number, line in enumerate(lines):
        read = read and read + len(line)
        if (read or 0) > 1500 or read and _OTHER_JOBS.match(line):
            break
        if len(line) > 200 or not re.match(re.escape(wanted) + r'\b', _words(line)):
            continue
        read = read or 1
        place = label = ''
        for below in lines[number + 1:number + 7]:
            if len(below) > 160 or _OTHER_JOBS.match(below) or _words(below).startswith(wanted):
                break
            if len(below) <= 30 and not label and (REMOTE_LABEL.search(below) or OFFICE_LABEL.search(below)):
                label = below
            place = place or _place_line(below)
        if place:
            return _labelled(place, label)
    return ''


def after_label(text):
    """The place after the page's own word "Location", on the same line or on the next one."""
    named = clean(_first(r'(?:\A|\n|\| ?)(?:Job )?(?:Location|Ubicaci[oó]n|Localiza[cç][aã]o)s? ?: ?([^\n|]{2,80}?)(?:\n| \||\. |\Z)', text))
    if known(named):
        return named
    below = re.search(r'\n(?:Available in|(?:Job |Work )?Locations?)\n([^\n]{2,80})\n([^\n]*)', text, re.I)
    # Two places in a row are the filters of a job search.
    return clean(below[1]) if below and known(clean(below[1])) and not known(clean(below[2])) else ''


# Below the title, these sites show the department or the employer, which can look like a place.
_OWN_RULES_ONLY = ('.gupy.io', 'linkedin.com', 'lever.co', 'apply.workable.com', 'ats.rippling.com', 'jobs.smartrecruiters.com',
                   '.myworkdayjobs.com')


def from_page(url, title, body):
    """The place a saved posting page shows in its header or footer, or ''."""
    shown = _known_site(url, title, body)
    if names_place(shown) or (urlsplit(url or '').hostname or '').lower().endswith(_OWN_RULES_ONLY):
        return shown
    # A board link can open the employer's own site, so every other host gets the general rules too.
    text = re.sub(r'[ \t\xa0]*\n\s*', '\n', body or '').strip()
    beside = beside_title(title, text) or after_label(text)
    return _labelled(beside, shown) if beside else shown


def _known_site(url, title, body):
    """The place in the header or footer of a job site whose page layout is known, or ''."""
    host = (urlsplit(url or '').hostname or '').lower()
    text = re.sub(r'[ \t\xa0]*\n\s*', '\n', body or '').strip()
    if not text:
        return ''
    if host.endswith('greenhouse.io'):
        return clean(_first(r'\A(?:(?:Back to|Volver|Voltar|Retour|Zurück)\b[^\n]*\n)?(?!(?:Back to|Volver|Voltar|Retour|Zurück)\b)[^\n]+\n([^\n]{2,500})\n(?:Apply(?: now)?|Aplicar|Solicitar|Candidatar-se|Postuler|Bewerben)\n', text + '\n'))
    if host.startswith('jobs.') and host.endswith('lever.co'):
        # "Cebu, PhilippinesUS - US /Full Time /Remote": the place and the department have no space between them.
        header = re.search(r'\n([^\n]+?)(?:/ ?(remote|hybrid|on-?site))?\nAPPLY FOR THIS JOB\b', text[:1200], re.I)
        if not header:
            return ''
        ends = [m.end() for m in re.finditer(r'(?<![ ,/][A-Z])(?<=[^\W\d_).]|[).])(?=[A-Z])', header[1])]
        starts = [header[1][:end] for end in ends]
        place = next(filter(known, starts), '') or next((start for start in starts if not start[-1].isupper()), '')
        return _labelled(place, header[2] or '')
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
        if header:
            return _labelled(header[2].title() if header[2].isupper() else header[2], header[3])
        # "SAAS · CIO · BUDAPEST", then the title: no work model on the page.
        above = _first(r'\n([^\n]{3,120})\n' + re.escape((title or '').strip()) + r'\n', text[:2500]) if title else ''
        place = above.split(' · ')[-1]
        return place.title() if ' · ' in above and known(place) else ''
    if host == 'jobs.smartrecruiters.com':
        # The last lines: the title again, the place, the job type, the button. Their words follow the page's language.
        lines = text.split('\n')
        repeats = [n for n in range(max(1, len(lines) - 7), len(lines) - 2) if lines[n] == lines[0]]
        return clean(lines[repeats[-1] + 1]) if repeats else ''
    if host.endswith('.gupy.io'):
        # Gupy is the job site of Brazilian employers. The header gives the work model only.
        model = _first(r'\n(?:Work model|Modelo de trabalho): ([^\n]+)\n', text)
        return _labelled('Brazil', model) if model else ''
    if host.endswith('linkedin.com'):
        header = re.search(r'\n([^\n·]{3,120}) · [^\n]*(?:ago|clicked|applicant)[^\n]*\n((?:[^\n]+\n){1,4})', text[:4000])
        return _labelled(header[1], header[2]) if header else ''
    if host.endswith('.breezy.hr'):
        header = re.search(r'\n([^\n]{3,80}?) [-–] (' + _OFFICE_WORD + '|' + _REMOTE_WORD + r')\b', text[:800], re.I)
        if header:
            return _labelled(header[1], header[2])
        # "Kaunas, LTFull-TimeLithuania" stands right above "Job OpeningsTest Engineer".
        place = _first(r'\n([^\n]{2,160})\nJob Openings', text[:800])
        kind = _JOB_TYPE.search(place)
        place = clean(place[:kind.start()] if kind else place)
        return place if known(place) else ''
    lines = text.split('\n')
    if len(lines) > 1 and len(lines[0]) > 8 and (title or '').casefold().startswith(lines[0].casefold()) and len(lines[1]) < 80:
        second = clean(lines[1])
        if rules.location_allowed(second) or rules.COUNTRY_RX.fullmatch(second) or rules.CODE_RX.search(second):
            return second
    return ''


# "Come build with us - remote" is not about the US, so the short codes count in capitals only.
_SCOPE = r'(?:the )?(United States|(?-i:U\.S\.A?\.?|USA?|UK|EU)|Canada|United Kingdom|India|LATAM|Latin America|Brazil|Europe|EMEA|APAC)'
_REMOTE_SCOPE = re.compile(
    r'\b' + _SCOPE + r'(?:[ -]based (?:fully )?remote (?:position|role|job|opportunity)| ?[-\u2013\u2014(,/] ?(?:fully )?remote\b)'
    r'|\b(?:work\w*|live|based|located|remote)\b[^.\n]{0,20}\banywhere (?:in|within|across) ' + _SCOPE + r'(?!\w)'
    r'|\b(?:fully )?remote(?: ?[-\u2013\u2014(,/:] ?| (?:in|within|from|across) )' + _SCOPE + r'(?!\w)', re.I)


def remote_scope(body):
    """The market a posting names next to its own word "remote", for a job whose location says only "Remote"."""
    found = [next(filter(None, m.groups())).strip() for m in _REMOTE_SCOPE.finditer(rules.strip(body or ''))]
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


def known(place):
    """The words are a place these rules know, not a phrase such as "See below"."""
    place = _plain(place) + ' / ' + place
    return bool(_named_market(place) or rules.location_allowed(place, remote=True) or rules.remote_country(place)
                or config.HOME.search(place))


def place_of(job, row=None):
    """The place on record. An empty location in one record does not hide the other."""
    return clean(job.get('loc')) or clean((row or {}).get('loc'))


def wants_office(loc):
    """The label asks for an office. "Hybrid / Mexico: Remote" also offers remote work; "Hybrid Remote" does not."""
    return bool(OFFICE_LABEL.search(loc) and not REMOTE_PLACE.search(
        re.sub(r'\bhybrid[ -/]{1,3}remote\b(?=\s*(?:$|/))|\bremote[ -/]{1,3}hybrid\b', ' ', loc, flags=re.I)))


# "Location: Santa Clara, CA / Remote, US" under a hybrid label.
_REMOTE_PLACE_LINE = re.compile(r'\blocations?: [^.\n]{0,60}(?:/|\bor\b|;) ?remote\b', re.I)


def remote_offered(job, loc, arrangement=''):
    """Any sign of remote work, so a doubt keeps the job in view."""
    text = _OTHER_REMOTE.sub(' ', rules.strip(job.get('body') or ''))
    if REGION_WORK.search(text):
        return True
    if _REMOTE_PLACE_LINE.search(text):
        return True
    if wants_office(loc):
        # The posting's own label asks for an office. Only a direct offer of remote work outweighs it,
        # not the remote flag of the board, which some boards also set for hybrid jobs.
        return bool(arrangement == 'remote' or rules.REMOTE_BODY.search(_REMOTE_COMPANY.sub(' ', text)))
    return bool(arrangement == 'remote' or job.get('remote')
                or REMOTE_LABEL.search(job.get('title') or '') or REMOTE_PLACE.search(loc) or REMOTE_TEXT.search(text))


def mentions_remote(job, loc, arrangement=''):
    """Any word of remote work in the posting. A job at home stays in view for it, even under a hybrid label."""
    # A job site lists other jobs under the posting, with their own remote labels.
    body = job.get('body') or ''
    heading = re.compile(r'^[ \t]*(?:(?:More|Similar|Related|Recommended|Other) (?:jobs|roles)|Vagas (?:similares|relacionadas))\b.{0,40}$', re.I | re.M)
    # The same words above the posting are a link of the site's menu.
    below = heading.search(body, min(len(body), 600))
    body = body[:below.start()] if below else body
    job = dict(job, body=body)
    text = _REMOTE_COMPANY.sub(' ', _OTHER_REMOTE.sub(' ', rules.strip(body)))
    return remote_offered(job, loc, arrangement) or bool(REMOTE_TEXT.search(text))


def marked_remote(job, loc, arrangement=''):
    """The posting itself marks this job remote, and no label asks for an office."""
    if wants_office(loc) or arrangement == 'onsite':
        return False
    return bool(arrangement == 'remote' or job.get('remote')
                or REMOTE_LABEL.search(job.get('title') or '') or REMOTE_PLACE.search(loc))


def locked_to(body, names):
    """The text asks candidates to live in, or to be allowed to work in, the named place."""
    text = rules.strip(body or '')
    name = r'\b(?:' + names + r')\b'
    return bool(any(re.search(lock + name, text, re.I) for lock in _LOCKS) or re.search(name + _ONLY, text, re.I))


# The application form asks every candidate the same questions, and its lists name every country.
_FORM = re.compile(r'\n(?:Create a Job Alert|Apply for this job\n(?=.*\n?.*(?:indicates a required|First Name))|Submit your application|First Name ?\*?)'
                   r'[ \t]*\n', re.I)


def advert(body):
    """The text of the posting without its application form."""
    text = re.sub(r'[ \t\xa0]*\n\s*', '\n', rules.LEVER_HEADER.sub(' ', body or ''))
    form = _FORM.search(text, min(len(text), 600))
    return text[:form.start()] if form else text


def tied_elsewhere(body):
    """The text asks candidates to live in, or to be allowed to work in, a place that is not on your list."""
    text = rules.strip(body or '')
    listed = _LISTED.search(text)
    if any(rx.search(text) for _name, rx in rules.HARD) or listed and not config.HOME.search(listed[1]):
        return True
    return any(match[1] not in ('us', 'eu') and not rules.location_allowed(match[1], remote=True) and not rules.remote_country(match[1])
               for match in _MUST_LIVE.finditer(text))


def settle(job, row=None, arrangement=''):
    """('valid' | 'home' | 'elsewhere' | '', the place) from fixed rules alone.

    valid: marked remote in a place on your list. home: a place where you can work,
    and no remote label, so only the arrangement is open. elsewhere: names a place abroad,
    and nothing in the posting offers remote work or hiring where you are.
    """
    loc = place_of(job, row)
    body = advert(job.get('body'))
    job = dict(job, body=body)
    # "LATAM QA Engineer" with the location "Remote - International" names its market in the title.
    anywhere = not names_place(rules.REMOTE_LOC.sub(' ', loc)) and bool(
        rules.REMOTE_LOC.search(loc) or config.HOME.search(job.get('title') or ''))
    home = bool(config.HOME.search(loc)) or anywhere and marked_remote(job, loc, arrangement)
    abroad = '' if home else rules.remote_country(loc, job.get('country'))
    if (home or abroad) and marked_remote(job, loc, arrangement):
        return ('' if tied_elsewhere(body) or abroad and locked_to(body, rules.REMOTE_COUNTRIES[abroad]) else 'valid'), loc
    if home:
        return 'home', loc
    if not names_place(loc):
        return '', loc
    if rules.location_allowed(loc) or rules.EUROPE_REGION.fullmatch(loc):
        return '', loc
    # The page repeats its own label, such as "Location: EMEA - Israel". That line is not a second hiring offer.
    label = re.sub(r'^(?:' + REMOTE + '|' + OFFICE + ') / ', '', loc)
    body = re.sub(r'(?m)^(?:locations?:? *)?' + re.escape(label) + r' *$', ' ', body, flags=re.I)
    if (not rules.strip(body).strip() or remote_offered(job, loc, arrangement)
            or rules.broader_hiring_evidence(body) or rules.says_anywhere(body) or rules.hires_at_home(rules.strip(body))):
        return '', loc
    return 'elsewhere', loc


# The western half of North America. Nobody lives there and in a place on the usual lists at the same time.
_FAR_ZONE = re.compile(r"(?<!not )(?<!n't )(?<!n’t )(?<!never )"
                       r'\b(?:must|need to|required to) be (?:located|based) in (?:the |a )?(?:PST|PT|PDT|MST|MT|Pacific|Mountain)\b(?: ?(?:/|or|and) ?(?:PST|PT|PDT|MST|MT|Pacific|Mountain)\b)? time ?zones?\b'
                       r'(?! ?(?:/|,|or\b|and\b) ?(?:the )?(?:[ECA][SD]?T|Eastern|Central|Atlantic|GMT|UTC|CET|BRT)\b)', re.I)


def _evidence(job, shared):
    registry = shared.evidence_registry(job)
    fields = {}
    for key, item in registry.items():
        fields.setdefault(item['field'], key)
    return [fields[field] for field in ('title', 'loc') if field in fields] or list(registry)[:1]


def market(job, value):
    """The place abroad that the page advertises the job for, or ''. Saved with the review, because the page can
    say more than the text that the board gives."""
    away = (value['bucket'] == 'check' and value['location_eligible'] == 'unclear'
            and rules.advertised_elsewhere(job.get('loc'), job.get('title'), job.get('body')))
    return job['loc'] if away else ''


def decide(job, value, shared):
    """The review result after the fixed place rules. job['loc'] holds the place that find() gave.

    A review can only be moved where the page itself settles the place. Everything else stays as reviewed.
    """
    bucket = value['bucket']
    # An exclusion has passed the check of its quote, so it stands.
    if value.get('access_status') != 'live' or bucket in ('country', 'notqa', 'onsite', 'blocked', 'closed'):
        return value
    state, loc = settle(job, None, value.get('arrangement') or '')
    zone = _FAR_ZONE.search(advert(job.get('body')))
    shown = loc if len(loc) <= 80 else loc[:77].rstrip() + '...'
    if state == 'elsewhere' and bucket == 'check':
        change = dict(bucket='country', location_eligible='no', category='Wrong country',
                      reason=f'Located in {shown}. The posting offers no remote work.')
    elif zone and state not in ('valid', 'home') and bucket == 'check' and not rules.location_allowed(loc, remote=True):
        change = dict(bucket='country', location_eligible='no', category='Wrong country',
                      reason=f'The posting says: "{" ".join(zone[0].split())}".')
    elif (state == 'valid' and bucket == 'check' and value['location_eligible'] != 'yes'
          and value.get('reason') != DISPUTED):
        level = ('check' if value['software_qa'] != 'yes' else
                 'clean' if rules.TITLE_OK.search(job['title']) else
                 'level' if rules.BELOW_LEVEL.search(job['title']) else 'check')
        change = dict(bucket=level, location_eligible='yes', arrangement='remote',
                      category={'clean': 'Strong matches', 'check': 'Worth a glance', 'level': 'Backup opportunities'}[level],
                      reason=f'Remote job in {shown}, a place on your list.'
                             + (' Verify role and seniority.' if level == 'check' else ''))
    elif state == 'home' and bucket == 'check' and wants_office(loc) and (
            value.get('arrangement') == 'onsite' or not mentions_remote(job, loc, value.get('arrangement') or '')):
        change = dict(bucket='onsite', location_eligible='yes', arrangement='onsite', category='On-site / hybrid',
                      reason=f'Located in {shown}. The posting asks for work at the office.')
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
