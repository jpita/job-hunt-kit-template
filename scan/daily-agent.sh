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
LOCK="$STATE/.daily.lock"
PUMP_LOG="$STATE/chrome-pump.log"
STARTED=$(/bin/date +%s)
AGENT_SNAPSHOT="$STATE/work/agent-checks/$STARTED/before.json"

export NVM_DIR="${NVM_DIR:-$HOME/.nvm}"
[[ -s "$NVM_DIR/nvm.sh" ]] && . "$NVM_DIR/nvm.sh"

mkdir -p "$STATE"
setting() {
  "$PY" -c "import sys; sys.path.insert(0, '$SCAN_DIR'); import config; print(getattr(config.S, '$1', '') or getattr(config, '$1', '') or '$2')"
}
on() {
  "$PY" -c "import sys; sys.path.insert(0, '$SCAN_DIR'); import config; sys.exit(0 if getattr(config.S, '$1', False) else 1)"
}
PORT=$(setting PORT 8777) || exit 1
TIMEZONE=$(setting TIMEZONE UTC) || exit 1

if ! mkdir "$LOCK" 2>/dev/null; then
  if kill -0 "$(cat "$LOCK/pid" 2>/dev/null)" 2>/dev/null; then
    echo "A scan is already running (pid $(cat "$LOCK/pid"))" >&2
    exit 2
  fi
  rm -rf "$LOCK" && mkdir "$LOCK" || exit 1
fi
echo $$ >"$LOCK/pid"
# Keep the Mac awake for the whole run. A closed lid on battery still sleeps.
/usr/bin/caffeinate -i -w $$ &

BRIDGE_PID=""
PUMP_PID=""
BRIDGE_DIR=""

# The served page can save your marks and refreshes itself when a scan
# finishes. The file cannot, so it is only the fallback for a server that is down.
open_report() {
  if /usr/bin/curl -sf -m 5 -o /dev/null "http://127.0.0.1:$PORT/version"; then
    /usr/bin/open "http://127.0.0.1:$PORT/" >/dev/null 2>&1 || true
  else
    /usr/bin/open "$REPORT" >/dev/null 2>&1 || true
  fi
}

finish() {
  if [[ -n $BRIDGE_DIR && -d $BRIDGE_DIR ]]; then
    touch "$BRIDGE_DIR/finished"
    for _ in $(seq 60); do
      kill -0 "$PUMP_PID" 2>/dev/null || break
      sleep 2
    done
  fi
  [[ -n $PUMP_PID ]] && pkill -P "$PUMP_PID" 2>/dev/null
  [[ -n $PUMP_PID ]] && kill "$PUMP_PID" 2>/dev/null
  [[ -n $BRIDGE_PID ]] && kill "$BRIDGE_PID" 2>/dev/null
  rm -rf "$LOCK"
  open_report
}
# Opening the report is always the final action, even when a step failed.
trap finish EXIT

cd "$SCAN_DIR" || exit 1
STATUS=0
fail() { STATUS=1; }

# Steps without a browser first, so the Chrome session is not kept idle.
# Private sources: every me/sources/*.py writes STATE/sources/<name>.json.
for source in "$ME"/sources/*.py; do
  [[ -f $source ]] || continue
  PYTHONPATH="$SCAN_DIR" "$PY" "$source" >>"$STATE/board-slice.log" 2>>"$STATE/board-slice.err.log" || fail
done
"$PY" scan_agent.py --snapshot "$AGENT_SNAPSHOT" >>"$STATE/agent-check.log" 2>>"$STATE/agent-check.err.log" || fail

if ! "$PY" discover.py >>"$STATE/discover.log" 2>&1; then
  fail
  "$PY" runlog.py discovery --failure-since "$STARTED" || "$PY" runlog.py discovery --failed >>"$STATE/discover.log" 2>&1
fi

if ! "$PY" scan.py --slice >>"$STATE/board-slice.log" 2>>"$STATE/board-slice.err.log"; then
  fail
  "$PY" runlog.py boards --failure-since "$STARTED" || "$PY" runlog.py boards --failed >>"$STATE/board-slice.err.log" 2>&1
fi

# Every page read from here on goes through your real Chrome profile.
pgrep -x "Google Chrome" >/dev/null || { /usr/bin/open -g -a "Google Chrome"; sleep 20; }
if on LINKEDIN_SCAN; then
  "$PY" linkedin_scan.py >>"$STATE/linkedin.log" 2>&1 || fail
fi
BRIDGE_OUT=$(mktemp)
"$PY" chrome_bridge.py >"$BRIDGE_OUT" 2>>"$PUMP_LOG" &
BRIDGE_PID=$!
for _ in $(seq 50); do [[ -s $BRIDGE_OUT ]] && break; sleep 0.2; done
BRIDGE_DIR=$("$PY" -c 'import json,sys; print(json.load(open(sys.argv[1]))["directory"])' "$BRIDGE_OUT")
BRIDGE_NEXT=$("$PY" -c 'import json,sys; print(json.load(open(sys.argv[1]))["url"])' "$BRIDGE_OUT")
rm -f "$BRIDGE_OUT"
export JOBKIT_CHROME="$BRIDGE_DIR"
/bin/bash chrome_pump.sh "$BRIDGE_DIR" "$BRIDGE_NEXT" "$PUMP_LOG" &
PUMP_PID=$!

for _ in $(seq 90); do
  [[ -f $BRIDGE_DIR/ready || -f $BRIDGE_DIR/stopped ]] && break
  sleep 2
done
if [[ ! -f $BRIDGE_DIR/ready || -f $BRIDGE_DIR/stopped ]]; then
  echo "Chrome did not connect: $(cat "$BRIDGE_DIR/stopped" 2>/dev/null)" >>"$PUMP_LOG"
  "$PY" runlog.py google --failed >>"$STATE/google-scan.err.log" 2>&1
  "$PY" report.py >>"$STATE/report-refresh.log" 2>&1
  "$PY" runlog.py daily --exit-code 1 >>"$STATE/report-refresh.log" 2>&1
  exit 1
fi

TODAY=$(TZ="$TIMEZONE" /bin/date +%F)
"$PY" harvest.py >>"$STATE/harvest.log" 2>&1
case $? in
  0)
    if ! "$PY" google_scan.py "$STATE/harvest-$TODAY.json" >>"$STATE/google-scan.log" 2>>"$STATE/google-scan.err.log"; then
      fail
      "$PY" runlog.py google --failure-since "$STARTED" || "$PY" runlog.py google --failed >>"$STATE/google-scan.err.log" 2>&1
    fi ;;
  3) fail ;;
  *) fail; "$PY" runlog.py google --failed >>"$STATE/google-scan.err.log" 2>&1 ;;
esac

if ! "$PY" verify.py --bucket clean --bucket check >>"$STATE/verify.log" 2>>"$STATE/verify.err.log"; then
  fail
  "$PY" runlog.py verification --failed >>"$STATE/verify.err.log" 2>&1
fi

if on GMAIL_CHECK; then
  "$PY" gmail_check.py >>"$STATE/gmail-check.log" 2>&1 || fail
fi

if on REPORTED_CHECK; then
  if ! "$PY" reported_check.py >>"$STATE/reported-check.log" 2>>"$STATE/reported-check.err.log"; then
    fail
    "$PY" runlog.py reported --failed >>"$STATE/reported-check.err.log" 2>&1
  fi
fi

if [[ -f "$AGENT_SNAPSHOT" ]]; then
  if ! /usr/bin/caffeinate -i "$PY" scan_agent.py --since "$AGENT_SNAPSHOT" >>"$STATE/agent-check.log" 2>>"$STATE/agent-check.err.log"; then
    fail
    "$PY" runlog.py agent_check --failure-since "$STARTED" || "$PY" runlog.py agent_check --failed >>"$STATE/agent-check.err.log" 2>&1
  fi
else
  fail
fi

if [[ -f "$BRIDGE_DIR/stopped" ]]; then
  echo "Chrome stopped: $(cat "$BRIDGE_DIR/stopped")" >>"$PUMP_LOG"
  fail
fi

# Rebuild the report whatever the browser did, so the board results show
# even when Google was blocked.
if ! "$PY" report.py >>"$STATE/report-refresh.log" 2>&1; then
  "$PY" runlog.py report --failed >>"$STATE/report-refresh.log" 2>&1
  fail
fi

# Notify only when there is something to say.
"$PY" notify.py >>"$STATE/notify.log" 2>&1 || fail

"$PY" runlog.py daily --exit-code "$STATUS" >>"$STATE/report-refresh.log" 2>&1
if ! "$PY" report.py >>"$STATE/report-refresh.log" 2>&1; then
  STATUS=1
  "$PY" runlog.py daily --exit-code "$STATUS" >>"$STATE/report-refresh.log" 2>&1
fi

if [[ $STATUS -eq 0 ]] && on SHARE_EMAIL; then
  "$PY" share_email.py --queue >>"$STATE/share-email.log" 2>&1
fi

exit $STATUS
