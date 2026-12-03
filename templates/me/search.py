# Your job search settings. The scanner in scan/ reads this file.
#
# Filled in during setup, from the interview in SETUP.md, based on the role
# you want and where you can legally work from. Nothing here is role-specific
# by default: this file matches nothing until you (or Claude, during setup)
# fill it in.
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
# this one goes to "One level down".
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

# Chrome profile the scan reads pages with, through the Claude in Chrome
# extension. The first session of each run stops unless google.com shows this
# signed-in email. Leave empty to skip the check.
CHROME_PROFILE_EMAIL = ""

# The extension's device id for that Chrome, when more than one Chrome is
# connected. Ask Claude to list connected browsers to find it. Display names
# like "Browser 2" change order between sessions; the id does not.
CHROME_DEVICE = ""

# Highlight annual pay ranges whose upper end exceeds this amount in US dollars.
SALARY_THRESHOLD_USD = 90_000

# Enable after connecting Gmail to Claude Code.
GMAIL_CHECK = False
