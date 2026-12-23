#!/bin/bash
# Install the daily scan, its watchdog and the report server as launchd agents (macOS).
# With SHARE_EMAIL = True in me/search.py it also installs the share email sender.
#
#   scan/install-launchd.sh              write the plists, print the load commands
#   scan/install-launchd.sh --load       write them and load them now
#   HOUR=7 MINUTE=30 scan/install-launchd.sh   pick the daily time (default 08:12)
#   WATCH_HOUR=12 scan/install-launchd.sh       when the watchdog checks (default HOUR + 4)

set -eu

SCAN_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO="$(dirname "$SCAN_DIR")"
STATE="${JOBKIT_ME:-$REPO/me}/scan"
PYTHON="$(command -v python3 || true)"
PROVIDER=$("$PYTHON" "$SCAN_DIR/scan_agent.py" provider) || exit 1
AGENT=$(command -v "$PROVIDER") || { echo "Install $PROVIDER before scheduling the scan."; exit 1; }
CLAUDE=$(command -v claude) || { echo "Install claude: page reads use Claude in Chrome."; exit 1; }
NODE=$(command -v node || true)
HOUR="${HOUR:-8}"
MINUTE="${MINUTE:-12}"
WATCH_HOUR="${WATCH_HOUR:-$(( (HOUR + 4) % 24 ))}"
USER_ID="$(whoami)"
DEST="$HOME/Library/LaunchAgents"

[ -n "$PYTHON" ] || { echo "python3 not found on PATH"; exit 1; }
[ -f "$REPO/me/search.py" ] || [ -n "${JOBKIT_ME:-}" ] || { echo "me/search.py missing. Run: cp -R templates/me me"; exit 1; }

mkdir -p "$DEST" "$STATE"
PATHS="$(dirname "$PYTHON"):$(dirname "$AGENT"):$(dirname "$CLAUDE")${NODE:+:$(dirname "$NODE")}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

KINDS="job-scan job-scan-watchdog job-scan-server"
if "$PYTHON" -c "import sys; sys.path.insert(0, '$SCAN_DIR'); import config; sys.exit(0 if getattr(config.S, 'SHARE_EMAIL', False) else 1)"; then
  KINDS="$KINDS job-scan-share-email"
fi

for kind in $KINDS; do
  label="com.$USER_ID.$kind"
  sed -e "s|__LABEL__|$label|g" -e "s|__REPO__|$REPO|g" -e "s|__STATE__|$STATE|g" \
      -e "s|__PYTHON__|$PYTHON|g" -e "s|__HOME__|$HOME|g" \
      -e "s|__PATH__|$PATHS|g" -e "s|__HOUR__|$HOUR|g" -e "s|__MINUTE__|$MINUTE|g" \
      -e "s|__WATCH_HOUR__|$WATCH_HOUR|g" \
      "$SCAN_DIR/launchd/$kind.plist.template" > "$DEST/$label.plist"
  echo "wrote $DEST/$label.plist"
  cmd="launchctl bootout gui/$(id -u)/$label 2>/dev/null; launchctl bootstrap gui/$(id -u) $DEST/$label.plist"
  if [ "${1:-}" = "--load" ]; then
    eval "$cmd" && echo "loaded $label"
  else
    echo "  to load: $cmd"
  fi
done
