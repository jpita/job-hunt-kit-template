#!/usr/bin/env python3
"""The rules that judge one posting: is it the right role, and can you work there.

Kept apart from the scanners so there is one source of truth. google_scan.py
imports this. It has no network calls and no state.
Every personal value comes from me/search.py through config.
"""
import re, html

import config

NEVER = re.compile(r"(?!)")


def _rx(pattern):
    """A compiled pattern, or one that never matches when the key is empty."""
    return re.compile(pattern, re.I) if pattern else NEVER


def _key(name, default=""):
    return getattr(config.S, name, None) or default


# Your role and level. The patterns live in me/search.py.
TITLE_OK = config.TARGET_TITLE

# The only gate. A posting that matches none of these is not your kind of job.
# Everything past this point is judged and shown, never dropped.
# Keep generic words (like "automation" or "engineer") out of it, or unrelated
# jobs flood the "Worth a glance" list.
TITLE_RELEVANT = config.ROLE_GATE

# Titles in another language that are your kind of work. Kept reviewable.
ALT_LANGUAGE_ROLE = _rx(_key("ALT_LANGUAGE_ROLE"))
ALT_LANGUAGE_REASON = _key(
    "ALT_LANGUAGE_REASON", "title in another language; review scope and seniority")

TITLE_WEAK = config.EXCLUDE_TITLES

# Right kind of work, lower down. These go to "One level down", not to
# "Wrong kind of role".
BELOW_LEVEL = config.LOWER_LEVEL

# Placeholder postings, not jobs. Boards carry templates and test fixtures of
# their own, and they match every keyword a real posting does.
TITLE_JUNK = re.compile(
    r"\btest job\b|\[template\]|\btest role\b|req\s*#|uat-req|"
    r"-\s*test\s*$|\btest\s+\d+\s*$|-test-\d+", re.I)


# Soft reasons split in two. A logistics doubt is worth a glance: the role is
# right and only the arrangement is unclear. A role doubt is not: the job is
# the wrong kind of work, so it belongs in its own list.
# One bucket for all soft reasons buried the real rows under wrong-role rows.
NOT_QA_REASON = f"not a {config.ROLE_NOUN} at all"
LEVEL_REASON = f"title is not a {config.TARGET_LABEL}"
WRONG_ROLE_REASON = "title may not be a software role"
PHYSICAL_QUALITY_REASON = _key(
    "PHYSICAL_REASON", f"role is physical-product work, not {config.ROLE_NOUN}")

PHYSICAL_TITLE = _rx(_key("PHYSICAL_TITLE"))
PHYSICAL_BODY = _rx(_key("PHYSICAL_BODY"))
PHYSICAL_SOFTWARE_BODY = _rx(_key("PHYSICAL_SOFTWARE_BODY"))


def canonical_bucket(bucket):
    """Read the former wrong-role bucket as the combined non-software bucket."""
    return "notqa" if bucket == "role" else bucket


def physical_quality_role(title, body):
    """Resolve an ambiguous title using explicit physical-product evidence in the body.

    Off until PHYSICAL_TITLE and PHYSICAL_BODY are set in me/search.py.
    """
    return bool(PHYSICAL_TITLE.search(title) and PHYSICAL_BODY.search(body)
                and not PHYSICAL_SOFTWARE_BODY.search(body))


def title_bucket(soft):
    """Which list a row belongs in, given its soft reasons.

    "" means the soft reasons are all logistics, so it is worth a glance.
    """
    if NOT_QA_REASON in soft:
        return "notqa"
    if WRONG_ROLE_REASON in soft or PHYSICAL_QUALITY_REASON in soft:
        return "notqa"
    if LEVEL_REASON in soft:
        return "level"
    return ""

# ---------------------------------------------------------------- geography
# Allowlist, not a blocklist. A posting must name a place you can work from.
# Your places come from HOME_PLACES in me/search.py.
GEOGRAPHY_POLICY = _key("GEOGRAPHY_POLICY", "generic-v1")

# Places newly accepted by a later change of scope. A saved model review made
# before that change is judged again when it touches one of these.
IBERIA = _rx(r"\b(" + _key("NEW_SCOPE_PLACES") + r")\b" if _key("NEW_SCOPE_PLACES") else "")
NEW_SCOPE_COUNTRY_CODES = {c.upper() for c in _key("NEW_SCOPE_COUNTRY_CODES", [])}

# Regions you can work remotely from, such as "Europe|EU|EMEA". Empty means none.
REMOTE_REGIONS = _key("REMOTE_REGIONS")
REGION_TARGET = _key("REGION_TARGET", REMOTE_REGIONS and "your region")
ELIGIBILITY_TARGET = _key("ELIGIBILITY_TARGET", config.HOME_LABEL)
EUROPE_REGION = (re.compile(r"\b(" + REMOTE_REGIONS + r")\b", re.I)
                 if REMOTE_REGIONS else NEVER)
REMOTE_EUROPE = (re.compile(
    r"\bremote(?:ly|[- ]first)?(?:\s+|[-\u2013\u2014,/]\s*)(?:(?:work|role|position)\s+)?"
    r"(?:(?:in|within|across|throughout|from|anywhere in)\s+)?"
    r"(?:the\s+)?(?:UK\s+and\s+)?(?:" + REMOTE_REGIONS + r")\b|"
    r"\b(?:" + REMOTE_REGIONS + r")\s*[-,/]\s*remote\b", re.I)
    if REMOTE_REGIONS else NEVER)
UK_ONLY = re.compile(
    r"\b(?:UK|United Kingdom)[- ]only\b|"
    r"\b(?:remote|hiring)\s+only\s+(?:in|within)\s+(?:the\s+)?"
    r"(?:UK|United Kingdom)\b", re.I)
if config.GEO_OK.search("United Kingdom") or config.GEO_OK.search("UK"):
    UK_ONLY = NEVER
GEO_OK = config.GEO_OK

# Words that mean a row names your home. The stored flag also matches "anywhere".
HOME_NAMED = _rx(_key("HOME_NAMED")) if _key("HOME_NAMED") else config.HOME
HOME_FLAG = _rx(_key("HOME_FLAG")) if _key("HOME_FLAG") else config.HOME_OR_ANYWHERE
REGION_LABEL = _key("REGION_LABEL", "your region")

# A remote location scoped to a named country or city is a hiring boundary.
# An unrecognised scope stays in Worth a glance for a manual check.
REMOTE_SCOPED = re.compile(
    r"^\s*(?:fully\s+)?remote\s*[-\u2013\u2014,|/]\s*(\S.*)$"
    r"|^(\S.*?)\s*[-\u2013\u2014,|/]\s*(?:fully\s+)?remote\s*$", re.I)

# An "anywhere" word only counts when a hiring or remote phrase sits beside
# it. On its own it is usually company blurb or a job title, and it was
# silently clearing real office locations.
#
# Two real office roles read as Clean: "a global team of game lovers" sat
# deep in the blurb, and "the Global Medical Quality Lead" sat in the body.
HIRING_NEAR = re.compile(
    r"work(?:ing)?\s+(?:from|remotely)|fully\s+remote|100%\s+remote|"
    r"remote(?:[- ]first)?\s+(?:position|role|job|opportunity)|"
    r"hir(?:e|ed|ing)|eligib|"
    r"open\s+to\s+(?:candidates|applicants)|"
    # "candidates" and "applicants" are hiring words. "employees" is not:
    # "1,000+ employees in more than 20 countries ... global impact" is a
    # company-size boast, and it cleared a Bangalore office role.
    r"(?:candidates|applicants)\s+(?:in|from|located|based)", re.I)
NEAR = 80


# "anywhere in North America" is a hiring statement and a restriction at the
# same time.
SCOPED_TO = re.compile(
    r"\s*(?:in|within|across|throughout)\s+(?:the\s+)?"
    r"([A-Za-z][A-Za-z .&-]{2,28})", re.I)


def says_anywhere(text, limit=2000):
    """True only when an "anywhere" word has a hiring phrase next to it and
    is not immediately scoped to a place you cannot work from."""
    text = text or ""
    for m in GEO_OK.finditer(text[:limit]):
        if not HIRING_NEAR.search(text[max(0, m.start() - NEAR):m.end() + NEAR]):
            continue
        scope = SCOPED_TO.match(text, m.end())
        if scope:
            place = scope.group(1).strip().rstrip(".,")
            if not GEO_OK.search(place) and (COUNTRY_RX.search(place)
                                             or PLACE_RX.search(place)):
                continue
        return True
    return False


# A bare "Remote" with no country attached is fine. "Remote - US" is not.
BARE_REMOTE = re.compile(r"^[\s,\-|/]*(fully\s+)?remote[\s,\-|/]*$", re.I)

COUNTRIES = (
    r"united states|usa|u\.s\.a?|us|america|canada|mexico|united kingdom|uk|"
    r"england|scotland|wales|ireland|france|germany|deutschland|spain|portugal|"
    r"italy|netherlands|holland|belgium|luxembourg|switzerland|austria|poland|"
    r"czechia|czech republic|slovakia|hungary|romania|bulgaria|greece|turkey|"
    r"ukraine|serbia|croatia|denmark|sweden|norway|finland|iceland|estonia|"
    r"latvia|lithuania|india|pakistan|bangladesh|sri lanka|china|hong kong|"
    r"taiwan|japan|tokyo|korea|singapore|malaysia|indonesia|thailand|vietnam|"
    r"philippines|australia|new zealand|israel|uae|emirates|saudi arabia|qatar|"
    r"egypt|nigeria|kenya|south africa|morocco|colombia|argentina|chile|cyprus|"
    r"emea|apac|namer|eu|europe|north america|asia|africa|middle east|"
    r"benelux|nordics|dach"
)
COUNTRY_RX = re.compile(r"(?<![A-Za-z])(" + COUNTRIES + r")(?![A-Za-z])", re.I)
TITLE_REMOTE_SCOPE = re.compile(
    r"\bremote\s*[-\u2013\u2014,(/ ]\s*(?:the\s+)?("
    + COUNTRIES + r")(?![A-Za-z])", re.I)

# A named city or US state is just as restrictive as a country.
PLACES = (
    r"bangalore|bengaluru|hyderabad|pune|chennai|mumbai|delhi|gurgaon|noida|"
    r"san francisco|santa clara|san jose|palo alto|mountain view|sunnyvale|"
    r"seattle|austin|atlanta|boston|chicago|denver|new york|nyc|brooklyn|"
    r"los angeles|san diego|dallas|houston|miami|phoenix|portland|"
    r"toronto|vancouver|montreal|ottawa|london|dublin|berlin|munich|hamburg|"
    r"paris|amsterdam|madrid|barcelona|lisbon|milan|rome|zurich|geneva|"
    r"stockholm|oslo|copenhagen|helsinki|warsaw|krakow|prague|budapest|"
    r"bucharest|belgrade|kyiv|tel aviv|dubai|riyadh|sydney|melbourne|"
    r"auckland|tokyo|osaka|seoul|shanghai|beijing|shenzhen|bangkok|manila|"
    r"jakarta|kuala lumpur|ho chi minh|hanoi|lagos|nairobi|cairo|cape town|"
    r"alabama|alaska|arizona|arkansas|california|colorado|connecticut|"
    r"delaware|florida|georgia|hawaii|idaho|illinois|indiana|iowa|kansas|"
    r"kentucky|louisiana|maine|maryland|massachusetts|michigan|minnesota|"
    r"mississippi|missouri|montana|nebraska|nevada|new hampshire|new jersey|"
    r"new mexico|north carolina|north dakota|ohio|oklahoma|oregon|"
    r"pennsylvania|rhode island|south carolina|south dakota|tennessee|texas|"
    r"utah|vermont|virginia|washington|west virginia|wisconsin|wyoming"
)
PLACE_RX = re.compile(r"(?<![A-Za-z])(" + PLACES + r")(?![A-Za-z])", re.I)

# "Irvine, CA" / "Pittsburgh, PA" / "KOHO (CAN)" / "Espoo, FI" all pin a place.
CODE_RX = re.compile(r",\s*[A-Z]{2,3}\b|\(\s*[A-Z]{2,3}\s*\)")

# ISO alpha-2 codes the boards hand back directly. Only these are acceptable.
ISO_OK = config.ISO_OK

BASED_IN = re.compile(
    r"(?:based|located|residing|reside|living|hired|employed)\s+(?:in|within)\s+"
    r"(?:the\s+)?([A-Za-z][A-Za-z .&-]{2,30})", re.I)

# A US pay disclosure names the US without restricting hiring to it.
# A remote role was read as a US role by "pay range ... for applicants based
# within the United States is US$129,193", though it is open worldwide.
PAY_CONTEXT = re.compile(
    r"pay range|salary range|salary|compensation|annual pay|pay band|"
    r"remunerat|pay scale|pay transparency", re.I)

# A location that names no place at all is a remote signal by itself. Your
# home country is not: it is somewhere you can work, a different question.
REMOTE_LOC = re.compile(
    r"\b(worldwide|global|globally|anywhere|any country|any location|"
    r"international|multiple countries)\b", re.I)


_REGIONAL = _key("REGIONAL_TEAM")
REGIONAL_TEAM = (re.compile(r"(?:" + _REGIONAL + r")\b", re.I) if _REGIONAL else NEVER)
REGIONAL_HIRING = re.compile(
    r"candidates|applicants|talent|recruit|hir(?:e|ing)|teams?\s+(?:are\s+)?remote|"
    r"distributed\s+throughout|(?:be\s+)?based", re.I)
GLOBAL_HIRING = re.compile(
    r"\bwe\s+hire\s+(?:globally|worldwide|internationally)\b|"
    r"\b(?:candidates|applicants)\s+(?:from|in)\s+(?:any country|anywhere in the world)\b|"
    r"\bwork(?:ing)?\s+(?:remotely\s+)?from\s+(?:any country|anywhere in the world)\b", re.I)


def broader_hiring_evidence(body):
    """Hiring claims warrant review; worldwide customers alone do not."""
    text = strip(body or "")
    if GLOBAL_HIRING.search(text):
        return True
    if REMOTE_EUROPE.search(text):
        return True
    for m in REGIONAL_TEAM.finditer(text):
        if REGIONAL_HIRING.search(text[max(0, m.start() - 120):m.end() + 120]):
            return True
    return False


def remote_signal(job):
    """Use the same remote evidence for geography and saved model reviews."""
    title, loc, body = (job.get(k) or "" for k in ("title", "loc", "body"))
    return bool(job.get("remote") or REMOTE.search(f"{title} {loc}")
                or REMOTE_LOC.search(loc) or REMOTE_BODY.search(body[:1500])
                or REMOTE_EUROPE.search(body))


def location_allowed(place, remote=False):
    return bool(GEO_OK.search(place or "")
                or (remote and EUROPE_REGION.search(place or "")))


# {country code: names} of the countries where only a remote job is valid for you.
REMOTE_COUNTRIES = {code.upper(): names for code, names in (_key("REMOTE_COUNTRIES", {})).items()}
_REMOTE_COUNTRY = {code: re.compile(r"(?<!new )(?<![A-Za-z])(?:" + names + r")(?![A-Za-z])", re.I)
                   for code, names in REMOTE_COUNTRIES.items()}


def remote_country(place, country=""):
    """The code of a remote-only country that the place names, or ''."""
    country = (country or "").strip()
    if country.upper() in _REMOTE_COUNTRY:
        return country.upper()
    return next((code for code, rx in _REMOTE_COUNTRY.items()
                 if rx.search(place or "") or rx.fullmatch(country)), "")


def new_european_scope(job):
    """Evidence affected by the newly accepted scope (NEW_SCOPE_* and REMOTE_REGIONS)."""
    return bool(IBERIA.search(f'{job.get("title") or ""} {job.get("loc") or ""}')
                or (job.get("country") or "").upper() in NEW_SCOPE_COUNTRY_CODES
                or (remote_signal(job) and (EUROPE_REGION.search(job.get("loc") or "")
                    or REMOTE_EUROPE.search(strip(job.get("body") or "")))))


def geo_verdict(loc, country, body, title="", remote=False):
    """Return (hard, soft) reasons for the geography of one posting.

    A posting that says it is open anywhere wins over its office location:
    "Head of Quality Engineering (Remote - Work from Anywhere)" was filed as
    unclear because its location read "Gibraltar - Remote".
    """
    hard, soft = [], []
    loc = (loc or "").strip()

    def allowed(place):
        return location_allowed(place, remote) or bool(remote and remote_country(place))

    if UK_ONLY.search(f"{title} {strip(body)}"):
        return ["location: UK-only hiring"], soft

    # An explicit restriction in the title still applies to this particular role.
    title_scope = TITLE_REMOTE_SCOPE.search(title)
    if (title_scope and not (location_allowed(title_scope.group(1), remote=True) or remote_country(title_scope.group(1)))
            and not REMOTE_EUROPE.search(title)):
        return [f"title scopes remote to {title_scope.group(1)}"], soft

    # Explicit residence requirements still restrict a broad remote-Europe job.
    # A UK-only role does not become eligible because its employer has EU teams.
    based_places = []
    for m in BASED_IN.finditer(body or ""):
        place = m.group(1).split(". ", 1)[0].strip().rstrip(".,")
        if PAY_CONTEXT.search((body or "")[max(0, m.start() - 140):m.start()]):
            continue
        if COUNTRY_RX.search(place) and not allowed(place):
            based_places.append(place)
    if based_places:
        return [f"body says based in {based_places[0]}"], soft

    # A country code can describe the office, while the text offers wider hiring.
    # Conflicting evidence is a manual check, never automatic eligibility.
    country_conflict = country and country.upper() not in ISO_OK and not (remote and remote_country("", country))
    location_conflict = loc and not allowed(loc) and not BARE_REMOTE.match(loc)
    if remote and (country_conflict or location_conflict) and broader_hiring_evidence(body):
        restriction = f"board country {country.upper()}" if country_conflict else f"location {loc}"
        target = (f"{REGION_TARGET} eligibility" if REMOTE_EUROPE.search(strip(body))
                  else f"{ELIGIBILITY_TARGET} eligibility")
        return [], [f"broader hiring evidence conflicts with {restriction}; confirm {target}"]

    # The board's own country code is authoritative and beats any wording.
    # A body that says "global" while the posting is filed under country FR is
    # still an FR job.
    if country and country.upper() not in ISO_OK and not (remote and remote_country("", country)):
        return [f"board says country {country.upper()}"], soft

    # A title that says it is open anywhere outranks the office address.
    if says_anywhere(title, 200):
        return hard, soft

    # An allowlist means an unrecognised location is a place you cannot work
    # from, not a doubt. Only a bare "Remote" or a GEO_OK word gets past.
    names_a_place = bool(COUNTRY_RX.search(loc) or PLACE_RX.search(loc)
                         or CODE_RX.search(loc))

    # The body is weaker than the board's own location field. "A remote-first
    # company with a globally distributed team" is about your sofa, not your
    # country.
    if says_anywhere(body) and not names_a_place:
        return hard, soft

    if loc and not allowed(loc) and not BARE_REMOTE.match(loc):
        m = REMOTE_SCOPED.match(loc)
        if m:
            where = (m.group(1) or m.group(2) or "").strip()
            # "Remote - US" and "Remote, Poland" name a hiring boundary.
            # Unknown scopes still deserve a manual look.
            if COUNTRY_RX.search(where) or PLACE_RX.search(where):
                return [f"location: {loc}"], soft
            soft.append(f"remote, but hiring is scoped to {where}"[:90])
            return hard, soft
        return [f"location: {loc}"], soft

    for m in BASED_IN.finditer(body or ""):
        place = m.group(1).strip().rstrip(".,")
        if allowed(place):
            continue
        if PAY_CONTEXT.search((body or "")[max(0, m.start() - 140):m.start()]):
            continue
        if COUNTRY_RX.search(place):
            return [f"body says based in {place}"], soft
    if remote and re.search(r"\bEMEA\b", loc, re.I) and EUROPE_REGION.search("EMEA"):
        soft.append(f"remote EMEA; confirm hiring in {REGION_TARGET.replace('/', ' or ')}")
    return hard, soft

# HARD: legally or physically impossible. These are the only ones that drop a role.
# "available in the following states: AZ, CA, CO, FL, ..." is US-only said
# without the words "US only". Three or more state codes in a row is the tell.
US_STATES = ("AL|AK|AZ|AR|CA|CO|CT|DE|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|"
             "MI|MN|MS|MO|MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|"
             "TX|UT|VT|VA|WA|WV|WI|WY|DC")
STATE_LIST = re.compile(
    r"(?<![A-Za-z])(?:" + US_STATES + r")(?:\s*,\s*(?:" + US_STATES + r")){2,}"
    r"(?![A-Za-z])")

HARD = [
    ("US persons only", re.compile(r"u\.?s\.?\s+persons?|citizens? or lawful permanent|green card holder", re.I)),
    ("US work authorization", re.compile(r"authoriz(ed|ation) to work in the (united states|u\.?s)", re.I)),
    ("security clearance", re.compile(r"security clearance|\bITAR\b|critical infrastructure protection", re.I)),
    ("US only", re.compile(r"\bUS[- ]only\b|\bU\.S\. only\b|must (be located|reside) in the (united states|us)\b", re.I)),
    ("US-only remote", re.compile(
        r"\bwork(?:ing)?\s+from\s+anywhere(?:\s+you\s+like)?\s+in\s+"
        r"(?:the\s+)?(?:U\.S\.?|United States)\b", re.I)),
    ("hiring only in named US states", STATE_LIST),
]

# SOFT: probably wrong, but cheap to check. These demote to "maybe", never drop.
HYBRID = re.compile(r"\bhybrid\b|\bon[- ]site\b|days? (per|a) week in (the )?office", re.I)
SOFT = [("mentions hybrid or on-site", HYBRID)]
GOV_EQUIPMENT = re.compile(r"\bIRS\b[^|]{0,80}\bGFE\b", re.I)
REMOTE = re.compile(r"\bremote\b|\bdistributed\b|work from anywhere", re.I)
# In a location or a title, the bare word is enough. In body prose it is not:
# "distributed across the globe with hubs in Bengaluru" is a description of
# the company, and it was cancelling the hybrid flag on an office role.
REMOTE_BODY = re.compile(
    r"work(?:ing)?\s+(?:from\s+(?:home|anywhere)|remotely)|"
    r"fully\s+remote|100%\s+remote|remote[- ]first|"
    r"remote\s+(?:position|role|job|opportunity|work)|"
    r"this\s+(?:role|position)\s+is\s+remote", re.I)

def strip(h):
    """Plain text out of a board's HTML description."""
    return html.unescape(re.sub(r"<[^>]+>", " ", h or ""))


def strip_greenhouse(content):
    """Plain text out of a Greenhouse description. Its API sends the HTML with every tag escaped."""
    return strip(html.unescape(content or "")).replace("\xa0", " ")


# ---------------------------------------------------------------- pay
# Ashby hands back a formatted string. Greenhouse and Lever usually do not, so
# the range has to come out of the body text when it is there at all.
_CUR = r"(?:\$|US\$|USD|R\$|BRL|€|EUR|£|GBP|CA\$|CAD|A\$)"
_AMT = r"\d{1,3}(?:[.,]\d{3})+(?:[.,]\d{2})?|\d{2,3}(?:[.,]\d)?\s?[kK]\b|\d{4,7}"
# "$150-180k": the first figure takes the k of the second.
_AMT_SHORT = r"\d{2,3}(?=\s?(?:-|\u2013|\u2014)\s?(?:" + _CUR + r")?\s?\d{2,3}(?:[.,]\d)?\s?[kK]\b)"
SALARY_RANGE = re.compile(
    r"(" + _CUR + r")\s?(" + _AMT + r"|" + _AMT_SHORT + r")"
    r"(?:"
    # a dash or "to" may drop the second symbol
    r"\s?(?:-|\u2013|\u2014)\s?(" + _CUR + r")?\s?"
    r"|\s(?:to|through)\s(" + _CUR + r")?\s?"
    # Portuguese "a" must keep it, or "1,000 a lot of things" reads as a range
    r"|\s(?:a|ate|at\u00e9)\s(" + _CUR + r")\s?"
    r")"
    r"(" + _AMT + r")", re.I)
# A lone figure is only pay when a pay word sits just before it. Otherwise a
# referral bonus or a customer figure reads as a salary.
_PAY_WORD = (r"salary|salaries|compensation|base pay|base salary|pay range|"
             r"pay band|annual|annually|per year|per annum|/yr|OTE|remunera|"
             r"sal\u00e1rio|remunera\u00e7\u00e3o")
SALARY_ONE = re.compile(
    r"(?:" + _PAY_WORD + r")[^.\n]{0,60}?(" + _CUR + r")\s?(" + _AMT + r")", re.I)
# "$0 - $0" and similar placeholders are noise, and so is a lone tiny number.
_JUNK_PAY = re.compile(r"^\D*0\D*(?:-|\u2013|to)\D*0\D*$", re.I)


def salary(structured="", body=""):
    """A short pay string, or "". Structured value wins; body text is fallback."""
    if structured and structured.strip():
        return re.sub(r"\s+", " ", structured).strip()[:60]
    text = body or ""
    m = SALARY_RANGE.search(text)
    if m:
        cur, lo = m.group(1), m.group(2)
        if re.fullmatch(r"\d{2,3}", lo):
            lo += m.group(6)[-1]
        cur2 = m.group(3) or m.group(4) or m.group(5) or cur
        out = f"{cur}{lo} - {cur2}{m.group(6)}"
    else:
        m = SALARY_ONE.search(text)
        if not m:
            return ""
        out = f"{m.group(1)}{m.group(2)}"
    out = re.sub(r"\s+", " ", out).strip()
    return "" if _JUNK_PAY.match(out) else out[:60]


REMOTE_WORD = r'remote|zdaln\w+|remotely|remot[oa]s?|home[ -]office|teletrabalho|teletrabajo|[àa] dist[aâ]nc(?:e|ia)'
OFFICE_WORD = r'hybrid|h[íi]brid[oa]|on[- ]?site|presencial|in[- ]office|in[- ]person'
# In a location field these words mean remote work too. In a title or a text they can mean something else.
REMOTE_PLACE = REMOTE_WORD + r'|work(?:ing)? (?:from|at) home|home[- ]based|wfh|distributed|virtual(?:ly)?|telecommut\w*|telework\w*'
# Words in a location field that name no place.
_NO_PLACE = re.compile(
    r'\b(?:' + REMOTE_PLACE + '|' + OFFICE_WORD + r'|international|see (?:below|above)|working hours|schedule|and|or|the|in|fully|role|position|office|offices|headquarters|hq|multiple|various|several|any'
    r'|other|locations?|flexible|to be determined|tbd|n/?a|not specified|unspecified|see description|full[- ]time|part[- ]time)\b|\d+', re.I)


def names_place(loc):
    return bool(re.search(r'[^\W\d_]{2,}', _NO_PLACE.sub(' ', loc or '')))


# Hiring words that belong to a place named right after them, or right before them, in the same sentence.
HIRES_IN = re.compile(
    r"\b(?:hir(?:e|es|ing)|candidates?|applicants?|remote(?:ly)?|work(?:ing)? (?:from|in)|based|located|location|reside|residing|"
    r"living|open to|eligible|employ|contractors?|contrata\w*|candidat[oa]s?|vagas?|localiza\w+)\b[^.!?\n]{0,60}$", re.I)
HIRED_THERE = re.compile(r"^[^.!?\n]{0,25}\b(?:remote|candidates|applicants|residents|only|welcome)\b", re.I)
_HOME_PLACES = '|'.join(p for p in (_key('HOME_PLACES'), _key('NEW_SCOPE_PLACES'), REMOTE_REGIONS) if p)
_HOME_PLACE = re.compile(r'\b' + config.NOT_SALVADOR + '(?:' + _HOME_PLACES + r')\b', re.I) if _HOME_PLACES else NEVER
# "Eligible countries:" and then one country on each line.
_HOME_LINE = (re.compile(r'(?m)^[ \t]*[-\u2022*\u00b7][ \t]*(?:' + _HOME_PLACES + r')[ \t.;,]*$', re.I) if _HOME_PLACES else NEVER)


def hires_at_home(text):
    """The text offers to hire in one of your places. A region named in legal text, a product or
    a client list is not an offer."""
    return bool(_HOME_LINE.search(text)) or any(
        HIRES_IN.search(text[max(0, m.start() - 90):m.start()]) or HIRED_THERE.search(text[m.end():m.end() + 45])
        for m in _HOME_PLACE.finditer(text))


# "LondonEngineering - EU /Full-Time /Remote" is the header of a Lever page. EU is a department there.
LEVER_HEADER = re.compile(r'[^\n]*/[^\n]*\n\s*APPLY FOR THIS JOB\b', re.I)


def advertised_elsewhere(loc, title, body):
    """A named foreign market is a weak lead, not a proven legal exclusion."""
    loc = (loc or '').strip()
    loc = re.sub(r'\s*\(Any Location\)', '', loc, flags=re.I)
    if not loc or location_allowed(loc, remote=True) or BARE_REMOTE.match(loc):
        return False
    if not names_place(loc):
        return False
    text = (title or '') + ' ' + LEVER_HEADER.sub(' ', body or '')
    text = re.split(r'(?im)^\s*(?:other jobs at|more jobs at|similar jobs|applicant privacy notice)\b', text)[0]
    text = re.sub(r'\b(?:colleagues in|offices in|employees across) [^.!?\n]{1,110}[.!?]', ' ', text, flags=re.I)
    text = re.sub(r'\b(?:EEA(?:/UK)? (?:applicant )?privacy notice|European Economic Area .EEA.|Português .Brasil.|partner of Spain)', ' ', text, flags=re.I)
    if hires_at_home(text):
        return False
    if re.search(r"\b(?:within|inside) your (?:own |home )?country\b", text, re.I):
        return True
    # "Work from anywhere in India" names the only country it hires in.
    return not (broader_hiring_evidence(text) or re.search(
        r'\b(?:work(?:ing)? (?:remotely )?from anywhere(?! (?:in|within|across) (?!the (?:world|globe)))'
        r'|hire (?:globally|worldwide)|worldwide remote|remote worldwide)\b', text, re.I))
