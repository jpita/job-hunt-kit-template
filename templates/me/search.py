# Your job search settings. The scanner in scan/ reads this file.
#
# Filled in during setup, from the interview in SETUP.md, based on the role
# you want and where you can legally work from. Nothing here is role-specific
# by default: this file matches nothing until you (or Claude, during setup)
# fill it in. An empty pattern matches no job, except TARGET_TITLE.
#
# Regexes are plain strings. The scanner compiles them case-insensitive.
# Test a change with:  python3 scan/rejudge.py --dry

# Your name, as the report and the notification show it.
NAME = ""

# Your time zone (IANA name, e.g. "Europe/Lisbon", "America/Sao_Paulo").
# Sets "today" for harvest files and the report.
TIMEZONE = ""

# Local port for the report server (scan/serve.py).
PORT = 8777

# Short name of the job you want. Used in labels: "not a ROLE_NOUN".
ROLE_NOUN = ""

# Short name of the level you want. Used in labels.
TARGET_LABEL = ""

# Short name of where you can work from. Used in labels and filter buttons.
HOME_LABEL = ""

# The gate. A title that matches none of these is not your kind of job.
# It is still shown, in its own list, never dropped. Keep this broad: every
# word that could plausibly describe your kind of role.
ROLE_GATE = r""

# The right job at the right level. A title that passes ROLE_GATE but not
# this one goes to "One level down". Empty accepts every level.
TARGET_TITLE = r""

# Titles that match the gate words but are the wrong kind of work: adjacent
# roles that share your keywords but are not your job.
EXCLUDE_TITLES = r""

# Right kind of work, a level lower than you want. Role-agnostic default.
LOWER_LEVEL = r"\bjunior\b|\bjr\.?\b|mid[- ]level|intermediate|graduate|trainee"

# Places you can work from. A posting must name one of these, or say
# "remote" with no country, or say "anywhere / worldwide".
HOME_PLACES = r""

# ISO country codes the boards may return, that you can work in.
HOME_COUNTRY_CODES = []

# Google queries the daily scan runs. Each one is combined with the
# site: filter for Lever, Greenhouse and Ashby (see scan/harvest.py).
# One result page per query. Keep each query short, or Google drops terms.
GOOGLE_QUERIES = []

# Signed-in Chrome profile email. The scan checks this account before reading pages.
CHROME_PROFILE_EMAIL = ""

# Chrome device id for the signed-in bridge. Leave empty to use the current Chrome.
CHROME_DEVICE = ""

# Highlight annual pay ranges whose upper end exceeds this amount in US dollars.
SALARY_THRESHOLD_USD = 90_000

# ---- Optional. Every key below can stay as it is. ----

# Extra Google searches: one per extra job site, plus salary searches.
# Example: '("QA engineer" OR SDET)'. Empty turns them off.
GOOGLE_ROLES = ""
# Terms the salary searches exclude. Example: '-onsite -hybrid -"US only"'.
GOOGLE_SALARY_EXCLUSIONS = ""

# Job listing pages to read through Chrome, as
# (page url, host of its job links, regex of a job link path, short name).
LISTING_CARDS = []

# LinkedIn Jobs, read in the signed-in Chrome profile.
LINKEDIN_SCAN = False
LINKEDIN_SEARCHES = []        # LinkedIn job search URLs
LINKEDIN_FEED = False         # also read hiring posts in the feed; clicks "Embed this post" on a post
LINKEDIN_FEED_MATCH = ""      # what counts as a hiring post, in plain words
LINKEDIN_LANGUAGE = "English"

# Recheck the jobs you reported as being in the wrong list.
REPORTED_CHECK = False
# Note words that mean "wrong kind of role". Empty uses ROLE_NOUN.
REPORTED_ROLE_NOTES = r""

# Email yourself a short post about new jobs after a clean daily run.
SHARE_EMAIL = False
SHARE_EMAIL_TO = ""
SHARE_EMAIL_HASHTAGS = "#RemoteJobs"

# Remove saved links this many days after they were saved. Jobs that you marked, rated or reported stay.
# A job that is still advertised comes back as new. 0 keeps every link.
KEEP_LINKS_DAYS = 0

# Report server. Use "0.0.0.0" to open the report from other devices on your
# network, and list the host names they use in SERVE_EXTRA_HOSTS.
SERVE_HOST = "127.0.0.1"
SERVE_EXTRA_HOSTS = ()

# Lists that trigger a notification.
NOTIFY_BUCKETS = ("clean", "check")

# Extra report sections at the top, in order: {bucket: (title, note)}.
# Private sources in me/sources/ write rows with their own bucket name.
EXTRA_SECTIONS = {}
# Bucket for jobs in your home country that are remote. Empty: none.
HOME_REMOTE_BUCKET = ""
# Name shown for the posting reviewer.
AGENT_NAME = "Agent"
SOURCE_PENDING_REASON = "Waiting for a review of the full posting"
SOURCE_NOT_CHECKED = "Not checked yet"
ONSITE_WORDS = r"hybrid|on[- ]?site"
# Aggregator names to hide from the lists.
HIDE_AGGREGATORS = ()
# Extra link rows above the Clean list: (title, note, url).
SIDE_LINKS = ()
HOME_CHIP_TITLE = ""

# Job titles in another language that are still your kind of job.
ALT_LANGUAGE_ROLE = r""
ALT_LANGUAGE_REASON = "title in another language; review scope and seniority"

# Titles that may be physical-product quality work, the body words that
# prove it, and the body words that prove it is software after all.
PHYSICAL_TITLE = r""
PHYSICAL_BODY = r""
PHYSICAL_SOFTWARE_BODY = r""

# Places and regions beyond HOME_PLACES.
NEW_SCOPE_PLACES = r""          # places you added later; also scored in rank
NEW_SCOPE_COUNTRY_CODES = []
REMOTE_REGIONS = r""            # regions you can work remotely from, e.g. "Europe|EU|EEA"
# Countries where a job is valid for you only when it is remote: {code: names and cities}, e.g.
# {"AR": "argentina|buenos aires", "MX": "m[eé]xico"}. An on-site job there stays a wrong country.
REMOTE_COUNTRIES = {}
REGION_TARGET = ""
REGION_LABEL = ""
ELIGIBILITY_TARGET = ""         # label in "confirm <X> eligibility"; empty uses HOME_LABEL
REGIONAL_TEAM = r""             # words that show a team hires in your region
HOME_NAMED = r""                # what "names home" means in rank; empty uses HOME_PLACES
HOME_FLAG = r""                 # what sets a job's home flag; empty uses HOME_PLACES + anywhere
# Change this when you change your places: it expires saved reviews.
GEOGRAPHY_POLICY = "generic-v1"

# Posting review prompt. Empty values use generic text built from the keys above.
CLASSIFY_SKILL = ""             # folder of the job-classify skill
REVIEW_ROLE = ""
REVIEW_CONTEXT = ""             # who you are and where you can legally work
REVIEW_ROLE_NOTES = ""
REVIEW_EXCLUSIONS = ""
REVIEW_ACCEPTED_LOC = r""
REVIEW_EXCLUDED_TITLES = r""
REVIEW_CONTRADICTION = r""
LEGACY_REVIEW_SIGNATURES = ()
