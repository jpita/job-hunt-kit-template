# Example profile for the tests: a QA engineer in Brazil who also accepts Portugal, Spain and remote Europe.
import atexit, os, pathlib, sys, tempfile

SEARCH = dict(
    TARGET_TITLE='(senior|sr\\.?|staff|principal|lead|head of|director)[^|]{0,45}(qa\\b|quality|sdet\\b|tester\\b)|(senior|sr\\.?|staff|principal|lead|head of|director)[^|]{0,45}test(?:ing)?\\s+(engineer|developer|architect|lead|manager|analyst|automation)\\b|(qa\\b|quality|sdet\\b|tester\\b)[^|]{0,45}(lead|architect|manager|director)|test(?:ing)?\\s+(engineer|developer|architect|lead|manager)\\b|manager,?\\s+(?:of\\s+)?(qa\\b|quality|sdet|test)|(engineer|developer) in test|(senior|sr\\.?|staff|principal|lead)[^|]{0,40}(quality engineering|quality assurance|quality\\b)',
    ROLE_GATE='\\b(qa|quality|sdet|test|testing|tester)\\b|\\bautomation\\b[^|]{0,30}\\b(qa|quality|sdet|test|testing|tester)\\b|\\b(qa|quality|sdet|test|testing|tester)\\b[^|]{0,30}\\bautomation\\b',
    EXCLUDE_TITLES='intern\\b|manual tester|hardware|firmware|mechanical|clinical|sales|training|project quality|quality performance|network|service ?now|data (quality|engineering)|supplier|manufactur|nurse|patient|program manager|programme manager|electronic|powertrain|vehicle|field quality|technician|rf\\b|quality control|compliance|\\baml\\b|penetration test|pentest|coordinator',
    LOWER_LEVEL='manual (qa|quality|tester)|manual tester|\\bpleno\\b|\\bjunior\\b|\\bjr\\.?\\b|mid[- ]level|semi[- ]senior|freelance|crowdtest|\\banalista\\b',
    ALT_LANGUAGE_ROLE='\\banalista\\s+(?:de\\s+)?testes?\\b|\\banalista\\s+(?:de\\s+)?qualidade\\b[^|]{0,65}\\bsoftware\\b',
    ALT_LANGUAGE_REASON='software testing analyst; review scope and seniority',
    PHYSICAL_REASON='role describes physical-product quality, not software testing',
    GEOGRAPHY_POLICY='br-latam-pt-es-remote-europe-v2',
    NEW_SCOPE_PLACES='portugal|spain|españa|espana|lisbon|lisboa|porto|madrid|barcelona|valencia|seville|sevilla|malaga|málaga',
    REMOTE_REGIONS='Europe|European Union|EU|EEA|EMEA',
    HOME_PLACES='brazil|brasil|latam|latin america|south america|americas|portugal|spain|españa|espana|lisbon|lisboa|porto|madrid|barcelona|valencia|seville|sevilla|malaga|málaga|s(?:ã|a)o paulo|rio de janeiro|belo horizonte|bras(?:í|i)lia|curitiba|porto alegre|recife|salvador|fortaleza|campinas|florian(?:ó|o)polis|joinville|goi(?:â|a)nia',
    ROLE_NOUN='quality posting',
    TARGET_LABEL='staff-level quality role',
    HOME_LABEL='Brazil or LATAM',
    REMOTE_COUNTRIES={'AR': 'argentina|buenos aires', 'CO': 'colombia'},
    REGION_TARGET='Portugal/Spain',
    REGION_LABEL='Europe',
    ELIGIBILITY_TARGET='Brazil',
    REGIONAL_TEAM='brazil(?:ian)?|brasil|latam|latin america|south america|americas',
    HOME_NAMED='\\b(brazil|brasil|latam|latin america|south america)\\b',
    HOME_FLAG='\\bbrazil\\b|\\blatam\\b|\\bsouth america\\b|\\bworldwide\\b|\\bany(where| country)\\b',
    PHYSICAL_TITLE='\\bquality systems?\\b',
    PHYSICAL_BODY='\\b(food safety|HACCP|GFSI|SQF|cGMPs?)\\b|21\\s+CFR\\s+Part\\s+111',
    PHYSICAL_SOFTWARE_BODY='\\b(software testing|test automation|automated software tests?|Playwright|Cypress|Selenium)\\b',
    NEW_SCOPE_COUNTRY_CODES=['PT', 'ES'],
    REPORTED_ROLE_NOTES='not (?:a )?qa(?: (?:role|position|postion))?|not quality assurance in software|not tech|food quality assurance',
)

EXTRA = dict(NAME="", TIMEZONE="UTC", PORT=8777, HOME_COUNTRY_CODES=["BR", "PT", "ES"], GOOGLE_QUERIES=[])

SCAN = pathlib.Path(__file__).resolve().parents[1]


def bind(me):
    """Point later imports at this profile, even if another test loaded config first."""
    import importlib
    os.environ["JOBKIT_ME"] = str(me)
    loaded = sys.modules.get("config")
    if loaded is None or pathlib.Path(loaded.ME) == pathlib.Path(me):
        return
    importlib.reload(loaded)
    for name in ("rules", "scan_review"):
        module = sys.modules.get(name)
        if module is not None:
            importlib.reload(module)


def load(*names):
    """Import scanner modules against SEARCH, then put any earlier modules back.

    Other test files load their own profile first; this keeps both intact.
    """
    root = tempfile.TemporaryDirectory(prefix="jobkit-tests-")
    atexit.register(root.cleanup)
    me = pathlib.Path(root.name) / "me"
    me.mkdir()
    values = {**EXTRA, **SEARCH}
    (me / "search.py").write_text(
        "".join(f"{k} = {v!r}\n" for k, v in values.items()), encoding="utf-8")
    scanner = {p.stem for p in SCAN.glob("*.py")}
    saved = {n: sys.modules.pop(n) for n in list(sys.modules) if n in scanner}
    old_env = os.environ.get("JOBKIT_ME")
    os.environ["JOBKIT_ME"] = str(me)
    sys.path.insert(0, str(SCAN))
    try:
        loaded = [__import__(n) for n in names]
    finally:
        for n in [n for n in sys.modules if n in scanner]:
            sys.modules.pop(n)
        sys.modules.update(saved)
        if old_env is None:
            os.environ.pop("JOBKIT_ME", None)
        else:
            os.environ["JOBKIT_ME"] = old_env
    return loaded if len(loaded) > 1 else loaded[0]
