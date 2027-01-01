#!/bin/bash
# The daily run. launchd starts it once a day (see install-launchd.sh).
# Run it by hand the same way:  scan/daily-agent.sh
# A second copy exits while one runs.
# Posting review model: me/agent.json, or JOB_SCAN_AGENT=claude|codex,
# JOB_SCAN_CLAUDE_MODEL=haiku|sonnet, JOB_SCAN_EFFORT=low|medium|high.

set -u

SCAN_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO="$(dirname "$SCAN_DIR")"
ME="${JOBKIT_ME:-$REPO/me}"
STATE="$ME/scan"
REPORT="$STATE/report.html"
PY="${PYTHON:-$(command -v python3)}"
if [[ ${1:-} == --dry-run ]]; then
  shift
  exec "$PY" -B "$SCAN_DIR/tests/daily_dry_run.py" "$@"
fi
if [[ ${1:-} == --check ]]; then
  shift
  exec "$PY" -B "$SCAN_DIR/check_steps.py" "$@"
fi

limit() { "$PY" "$SCAN_DIR/run_limited.py" "$@"; }
step() {
  local seconds=$1 script=$2
  shift 2
  limit "$seconds" "${script##*/}" "$PY" "$script" "$@"
}
runlog() { step 30 runlog.py "$@"; }

LOCK="$STATE/.daily.lock"
PUMP_LOG="$STATE/chrome-pump.log"
STARTED=$(/bin/date +%s)
AGENT_SNAPSHOT="$STATE/work/agent-checks/$STARTED/before.json"

export NVM_DIR="${NVM_DIR:-$HOME/.nvm}"
[[ -s "$NVM_DIR/nvm.sh" ]] && . "$NVM_DIR/nvm.sh"

mkdir -p "$STATE"
STATUS=0
fail() { STATUS=1; }
probe() {
  limit 30 "$@"
  local status=$?
  if (( status > 1 )); then fail; fi
  return "$status"
}
setting() {
  limit 30 "setting $1" "$PY" -c "import sys; sys.path.insert(0, '$SCAN_DIR'); import config; print(getattr(config.S, '$1', '') or getattr(config, '$1', '') or '$2')"
}
on() {
  probe "setting $1" "$PY" -c "import sys; sys.path.insert(0, '$SCAN_DIR'); import config; sys.exit(0 if getattr(config.S, '$1', False) else 1)"
}
classifier() {
  probe "posting review setup" "$PY" -c "import sys; sys.path.insert(0, '$SCAN_DIR'); import scan_agent; sys.exit(0 if scan_agent.LAUNCHER.is_file() else 1)"
}
PORT=$(setting PORT 8777) || exit 1
TIMEZONE=$(setting TIMEZONE UTC) || exit 1

# A process id is used again after a crash, so the lock also holds when its owner started.
lock_owner_alive() {
  local pid
  pid=$(cat "$LOCK/pid" 2>/dev/null) || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  [[ -f "$LOCK/started" ]] || return 0
  [[ "$(LC_ALL=C /bin/ps -o lstart= -p "$pid" 2>/dev/null)" == "$(cat "$LOCK/started")" ]]
}
if ! mkdir "$LOCK" 2>/dev/null; then
  if lock_owner_alive; then
    echo "A scan is already running (pid $(cat "$LOCK/pid"))" >&2
    exit 2
  fi
  rm -rf "$LOCK" && mkdir "$LOCK" || exit 1
fi
echo $$ >"$LOCK/pid"
LC_ALL=C /bin/ps -o lstart= -p $$ >"$LOCK/started"
# Keep the Mac awake for the whole run. A closed lid on battery still sleeps.
if [[ ${JOBKIT_DRY_RUN_FIXTURE:-} != 1 ]]; then
  /usr/bin/caffeinate -i -w $$ &
fi

# The served page can save your marks and refreshes itself when a scan
# finishes. The file cannot, so it is only the fallback for a server that is down.
open_report() {
  [[ ${JOBKIT_DRY_RUN_FIXTURE:-} != 1 ]] || return 0
  local page="$REPORT" end=$((SECONDS + 30)) left
  # The server can be slow or starting again right after a scan.
  while left=$((end - SECONDS)); (( left > 0 )); do
    if /usr/bin/curl -sf -m "$left" -o /dev/null "http://127.0.0.1:$PORT/version"; then
      page="http://127.0.0.1:$PORT/"
      break
    fi
    sleep 2
  done
  limit 15 "open report" /usr/bin/open "$page" >/dev/null || true
}

finish() {
  # Ask each Chrome session to close its tab, stop what is left, then close any recorded tab.
  limit 90 "tab cleanup" "$PY" "$SCAN_DIR/chrome_tabs.py" --stop-all >>"$PUMP_LOG" 2>&1 || true
  pkill -f "$SCAN_DIR/chrome_pump.sh" 2>/dev/null || true
  pkill -f "$SCAN_DIR/chrome_bridge.py" 2>/dev/null || true
  rm -rf "$LOCK"
  open_report
}
# Opening the report is always the final action, even when a step failed.
trap finish EXIT
trap 'exit 143' TERM

cd "$SCAN_DIR" || exit 1

# Close the tabs of sessions that an earlier run left behind.
step 60 chrome_tabs.py --sweep >>"$PUMP_LOG" 2>&1 || true

# Old links go before the snapshot, so a job that comes back in this run is reviewed in this run.
step 600 old_links.py --apply >>"$STATE/old-links.log" 2>&1 || fail

# Steps without a browser first, so the Chrome session is not kept idle.
# Private sources: every me/sources/*.py writes STATE/sources/<name>.json.
for source in "$ME"/sources/*.py; do
  [[ -f $source ]] || continue
  PYTHONPATH="$SCAN_DIR" step 1200 "$source" >>"$STATE/board-slice.log" 2>>"$STATE/board-slice.err.log" || fail
done
if classifier; then
  step 300 scan_agent.py --snapshot "$AGENT_SNAPSHOT" >>"$STATE/agent-check.log" 2>>"$STATE/agent-check.err.log" || fail
fi

if ! step 1800 discover.py >>"$STATE/discover.log" 2>&1; then
  fail
  runlog discovery --failure-since "$STARTED" || runlog discovery --failed >>"$STATE/discover.log" 2>&1
fi

if ! step 2700 scan.py --slice >>"$STATE/board-slice.log" 2>>"$STATE/board-slice.err.log"; then
  fail
  runlog boards --failure-since "$STARTED" || runlog boards --failed >>"$STATE/board-slice.err.log" 2>&1
fi

# The Chrome steps start Claude sessions. A login that ended is recorded here, once, with what to do.
step 60 claude_login.py >>"$PUMP_LOG" 2>&1 || fail

# Page reads use the signed-in Chrome profile.
if on LINKEDIN_SCAN; then
  if ! step 1800 linkedin_scan.py >>"$STATE/linkedin.log" 2>&1; then
    fail
    runlog linkedin --failure-since "$STARTED" || runlog linkedin --failed >>"$STATE/linkedin.log" 2>&1
  fi
fi
TODAY=$(TZ="$TIMEZONE" /bin/date +%F)
step 2700 harvest.py >>"$STATE/harvest.log" 2>&1
HARVEST=$?
case $HARVEST in
  0|4)
    (( HARVEST == 0 )) || fail
    if ! step 3600 google_scan.py "$STATE/harvest-$TODAY.json" >>"$STATE/google-scan.log" 2>>"$STATE/google-scan.err.log"; then
      fail
      runlog google --failure-since "$STARTED" || runlog google --failed >>"$STATE/google-scan.err.log" 2>&1
    fi ;;
  3)
    fail
    if ! step 3600 google_scan.py --all-known "$STATE/harvest-$TODAY.json" >>"$STATE/google-scan.log" 2>>"$STATE/google-scan.err.log"; then
      runlog google --failure-since "$STARTED" || runlog google --failed >>"$STATE/google-scan.err.log" 2>&1
    fi ;;
  *)
    fail
    runlog google --failure-since "$STARTED" || runlog google --failed >>"$STATE/google-scan.err.log" 2>&1 ;;
esac

if ! step 3600 verify.py --budget 3000 --bucket clean --bucket check --bucket level >>"$STATE/verify.log" 2>>"$STATE/verify.err.log"; then
  fail
  runlog verification --failure-since "$STARTED" || runlog verification --failed >>"$STATE/verify.err.log" 2>&1
fi

if on REPORTED_CHECK; then
  if ! step 2700 reported_check.py >>"$STATE/reported-check.log" 2>>"$STATE/reported-check.err.log"; then
    fail
    runlog reported --failure-since "$STARTED" || runlog reported --failed >>"$STATE/reported-check.err.log" 2>&1
  fi
fi

if ! classifier; then
  step 3600 scan_agent.py review >>"$STATE/posting-review.log" 2>&1 || fail
elif [[ -f "$AGENT_SNAPSHOT" ]]; then
  if ! step 3600 scan_agent.py --since "$AGENT_SNAPSHOT" >>"$STATE/agent-check.log" 2>>"$STATE/agent-check.err.log"; then
    fail
    runlog agent_check --failure-since "$STARTED" || runlog agent_check --failed >>"$STATE/agent-check.err.log" 2>&1
  fi
else
  fail
fi

# Rebuild the report whatever the browser did, so the board results show
# even when Google was blocked.
if ! step 600 report.py >>"$STATE/report-refresh.log" 2>&1; then
  runlog report --failed >>"$STATE/report-refresh.log" 2>&1
  fail
fi

# Notify only when there is something to say.
step 120 notify.py >>"$STATE/notify.log" 2>&1 || fail

runlog daily --exit-code "$STATUS" >>"$STATE/report-refresh.log" 2>&1 || fail
if ! step 600 report.py >>"$STATE/report-refresh.log" 2>&1; then
  STATUS=1
  runlog daily --exit-code "$STATUS" >>"$STATE/report-refresh.log" 2>&1
fi

recorded_status=$STATUS
if [[ $STATUS -eq 0 ]] && on SHARE_EMAIL; then
  step 120 share_email.py --queue >>"$STATE/share-email.log" 2>&1 || fail
fi

step 300 cleanup_work.py --apply >>"$STATE/agent-check.log" 2>>"$STATE/agent-check.err.log" || fail
if (( STATUS != recorded_status )); then
  runlog daily --exit-code "$STATUS" >>"$STATE/report-refresh.log" 2>&1
  step 600 report.py >>"$STATE/report-refresh.log" 2>&1
fi

exit $STATUS
