#!/bin/bash
# One-time setup. Safe to run again: it never overwrites files in me/.
set -u
KIT="$(cd "$(dirname "$0")" && pwd)"
cd "$KIT" || exit 1

mkdir -p me
for f in $(cd templates/me && find . -type f); do
  [ -e "me/$f" ] || { mkdir -p "me/$(dirname "$f")"; cp "templates/me/$f" "me/$f"; echo "created me/${f#./}"; }
done

python3 scan/scan_agent.py setup "$@" || exit 1
provider=$(python3 scan/scan_agent.py provider) || exit 1
if [ "$provider" = codex ]; then
  skills="$HOME/.agents/skills"
else
  skills="$HOME/.claude/skills"
fi
mkdir -p "$skills"
if [ -L "$skills/job-fit" ] || [ ! -e "$skills/job-fit" ]; then
  ln -sfn "$KIT/skills/job-fit" "$skills/job-fit"
  echo "linked $skills/job-fit"
else
  echo "$skills/job-fit already exists"
fi

# A private Python for the CV builder. Homebrew Python refuses a global pip install.
if [ ! -x me/.venv/bin/python ]; then
  python3 -m venv me/.venv && me/.venv/bin/pip install -q reportlab && echo "created me/.venv with reportlab"
fi
me/.venv/bin/python -c "import reportlab" 2>/dev/null && echo "ok reportlab" || echo "MISSING reportlab in me/.venv"
command -v pdftotext >/dev/null && echo "ok pdftotext" || echo "MISSING pdftotext: brew install poppler"
command -v "$provider" >/dev/null && echo "ok $provider" || echo "MISSING $provider CLI"
command -v claude >/dev/null && echo "ok claude (pages load through Claude in Chrome)" || echo "MISSING claude CLI: the daily scan loads pages through Claude in Chrome"
