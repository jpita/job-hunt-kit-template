#!/bin/bash
# The daily run. launchd starts it once a day (see install-launchd.sh).
# Run it by hand the same way:  scan/daily-agent.sh
# A second copy exits while one runs.

set -u

SCAN_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO="$(dirname "$SCAN_DIR")"
ME="${JOBKIT_ME:-$REPO/me}"
STATE="$ME/scan"
REPORT="$STATE/report.html"
PY="${PYTHON:-$(command -v python3)}"
LOCK="$STATE/.daily.lock"
PUMP_LOG="$STATE/chrome-pump.log"

mkdir -p "$STATE"
PORT=$("$PY" -c "import sys; sys.path.insert(0, '$SCAN_DIR'); import config; print(config.PORT)") || exit 1
TIMEZONE=$("$PY" -c "import sys; sys.path.insert(0, '$SCAN_DIR'); import config; print(config.TIMEZONE or 'UTC')") || exit 1

if ! mkdir "$LOCK" 2>/dev/null; then
  if kill -0 "$(cat "$LOCK/pid" 2>/dev/null)" 2>/dev/null; then
    echo "A scan is already running (pid $(cat "$LOCK/pid"))" >&2
    exit 2
  fi
  rm -rf "$LOCK" && mkdir "$LOCK" || exit 1
fi
echo $$ >"$LOCK/pid"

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
STARTED=$("$PY" -c 'import runlog; print(runlog.now())') || exit 1

# Steps without a browser first, so the Chrome session is not kept idle.
"$PY" discover.py >>"$STATE/discover.log" 2>&1 || echo "discover.py failed, continuing" >>"$STATE/discover.log"
"$PY" scan.py --slice >>"$STATE/board-slice.log" 2>>"$STATE/board-slice.err.log" || STATUS=1

# Every page read from here on goes through your real Chrome profile.
pgrep -x "Google Chrome" >/dev/null || { /usr/bin/open -g -a "Google Chrome"; sleep 20; }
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
  "$PY" runlog.py google >>"$STATE/report-refresh.log" 2>&1
  "$PY" report.py >>"$STATE/report-refresh.log" 2>&1
  "$PY" runlog.py daily >>"$STATE/report-refresh.log" 2>&1
  exit 1
fi

TODAY=$(TZ="$TIMEZONE" /bin/date +%F)
"$PY" harvest.py >>"$STATE/harvest.log" 2>&1
case $? in
  0) "$PY" google_scan.py "$STATE/harvest-$TODAY.json" >>"$STATE/google-scan.log" 2>&1 || STATUS=1 ;;
  3) STATUS=1 ;;
  *) STATUS=1; "$PY" runlog.py google >>"$STATE/google-scan.log" 2>&1 ;;
esac

"$PY" verify.py --bucket clean --bucket check --bucket level >>"$STATE/verification.log" 2>&1 || STATUS=1
if "$PY" -c 'import config, sys; sys.exit(0 if getattr(config.S, "GMAIL_CHECK", False) else 1)'; then
  "$PY" gmail_check.py >>"$STATE/gmail-check.log" 2>&1 || STATUS=1
fi

"$PY" scan_agent.py review >>"$STATE/posting-review.log" 2>&1 || STATUS=1

if [[ -f "$BRIDGE_DIR/stopped" ]]; then
  echo "Chrome stopped: $(cat "$BRIDGE_DIR/stopped")" >>"$PUMP_LOG"
  STATUS=1
fi

# Rebuild the report whatever the browser did, so the board results show
# even when Google was blocked.
"$PY" report.py >>"$STATE/report-refresh.log" 2>&1 || STATUS=1

# Notify only when there is something to say.
"$PY" notify.py >>"$STATE/notify.log" 2>&1

"$PY" - "$STARTED" <<'PYTHON' || STATUS=1
import sys
import runlog

for kind in ("boards", "google"):
    record = runlog.last(kind, ok_only=False)
    if not record.get("ok") or record["when"] < sys.argv[1]:
        sys.exit(1)
    if kind == "google" and "urls_in" not in record:
        sys.exit(1)
PYTHON
if [ "$STATUS" -eq 0 ]; then
  "$PY" runlog.py daily --ok
else
  "$PY" runlog.py daily
fi
exit $STATUS
