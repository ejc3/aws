#!/usr/bin/env bash
# macrun-hw-check.sh -- read-only hardware health check for macOS CI runners (#1768).
#
# Detects broken Mac hardware before promoting a unit into the CI pool or when a
# flapping/busy-drop alarm fires:
#   1. Abrupt restarts (`last reboot` entries immediately preceded by another `reboot`
#      rather than `shutdown`): fails if >= MACRUN_HW_MAX_ABRUPT_24H (default 2) in 24h
#      or >= MACRUN_HW_MAX_ABRUPT_7D (default 3) in 7d.
#   2. PMU under-voltage / power-reset faults (`AppleSPMIPMU` / `DumpPanic` in last 24h:
#      `vddmain_uvlo` or `por_warn`). Scoped to kernel/DumpPanic processes so previous
#      `log show` invocations never self-match, and excludes clean `pmu fault log: sw_reset`/`none`.
#   3. Recent kernel panic reports (`*.panic`, `panic-full-*.ips`) in DiagnosticReports (last 7d).
#   4. Active thermal throttling (`pmset -g therm` `CPU_Speed_Limit < 100`).
#
# Fails closed if `last`, `log show`, or `pmset` cannot read host state.
# Exits 0 if healthy, 1 if any hardware fault or read failure is detected, 2 on invalid config.
set -euo pipefail

export PATH="/opt/homebrew/opt/python@3.12/bin:/opt/homebrew/bin:${PATH:-/usr/bin:/bin:/usr/sbin:/sbin}"

MAX_24H=${MACRUN_HW_MAX_ABRUPT_24H:-2}
MAX_7D=${MACRUN_HW_MAX_ABRUPT_7D:-3}
DIAG_DIR=${MACRUN_HW_DIAG_DIR:-/Library/Logs/DiagnosticReports}
NOW_EPOCH=${MACRUN_HW_NOW_EPOCH:-}

for pair in "MACRUN_HW_MAX_ABRUPT_24H:$MAX_24H" "MACRUN_HW_MAX_ABRUPT_7D:$MAX_7D"; do
  name=${pair%%:*}
  val=${pair#*:}
  if [[ ! $val =~ ^[0-9]+$ ]] || [ "$((10#$val))" -le 0 ]; then
    echo "hw-check: invalid $name='$val' (expected positive integer)" >&2
    exit 2
  fi
done
MAX_24H=$((10#$MAX_24H))
MAX_7D=$((10#$MAX_7D))

if [ -n "$NOW_EPOCH" ] && [[ ! $NOW_EPOCH =~ ^[0-9]+$ ]]; then
  echo "hw-check: invalid MACRUN_HW_NOW_EPOCH='$NOW_EPOCH'" >&2
  exit 2
fi

PY=$(command -v python3.12 || command -v python3 || true)
[ -n "$PY" ] || { echo "hw-check: python3 not found" >&2; exit 2; }

failed=0

# 1. Abrupt restarts via `last reboot` (fail closed if `last` fails)
last_rc=0
last_out=$(last reboot </dev/null 2>&1) || last_rc=$?
if [ "$last_rc" -ne 0 ]; then
  echo "FAIL: unable to read reboot history (last reboot exited $last_rc)" >&2
  failed=1
elif ! "$PY" -c '
import datetime, re, sys

max_24h = int(sys.argv[1])
max_7d = int(sys.argv[2])
now = (
    datetime.datetime.fromtimestamp(int(sys.argv[3]), tz=datetime.timezone.utc).replace(tzinfo=None)
    if sys.argv[3]
    else datetime.datetime.now()
)

# macOS `last reboot` outputs newest-first lines like:
#   reboot time                                Mon Dec 28 13:12
#   shutdown time                              Mon Dec 21 21:23
#   reboot    ~                                Mon Dec 28 13:12
pat = re.compile(r"^(reboot|shutdown)\b.*?\b(Mon|Tue|Wed|Thu|Fri|Sat|Sun)\s+([A-Z][a-z]{2})\s+(\d{1,2})\s+(\d{2}:\d{2})\b")
events = []
cur_year = now.year
prev_dt = now
max_future = now + datetime.timedelta(minutes=5)
for line in sys.stdin:
    m = pat.search(line.strip())
    if not m:
        continue
    kind, wday, mon, day, hm = m.groups()
    # Walk backward in year so entries never map into the future (nor wrap >1-year-old records into this week)
    parsed = None
    for y in range(cur_year, cur_year - 6, -1):
        try:
            cand = datetime.datetime.strptime(f"{y} {mon} {int(day):02d} {hm}", "%Y %b %d %H:%M")
        except ValueError:
            continue
        if cand > max_future or cand > prev_dt + datetime.timedelta(days=1):
            continue
        if cand.strftime("%a") != wday:
            continue
        parsed = cand
        cur_year = y
        break
    if parsed is None:
        # Fallback if weekday omitted/mismatched: still enforce non-future monotonic bound
        for y in (cur_year, cur_year - 1):
            try:
                cand = datetime.datetime.strptime(f"{y} {mon} {int(day):02d} {hm}", "%Y %b %d %H:%M")
            except ValueError:
                continue
            if cand <= max_future and cand <= prev_dt + datetime.timedelta(days=1):
                parsed = cand
                cur_year = y
                break
    if parsed is None:
        continue
    prev_dt = parsed
    events.append((kind, parsed))

abrupt_24h = []
abrupt_7d = []
for i, (kind, dt) in enumerate(events):
    if kind != "reboot":
        continue
    age = now - dt
    if age < datetime.timedelta(0):
        continue
    if age > datetime.timedelta(days=7):
        break
    # Pair sequentially with the immediately preceding chronological event (events[i + 1]).
    # Initial boot at the end of wtmp has no prior event and is not an abrupt crash.
    if i + 1 >= len(events):
        continue
    prev_kind = events[i + 1][0]
    if prev_kind != "shutdown":
        ts = dt.strftime("%Y-%m-%d %H:%M")
        abrupt_7d.append(ts)
        if age <= datetime.timedelta(hours=24):
            abrupt_24h.append(ts)

print(f"[hw-check] abrupt reboots: {len(abrupt_24h)} in 24h (limit <{max_24h}), {len(abrupt_7d)} in 7d (limit <{max_7d})")
if abrupt_7d:
    print("[hw-check]   abrupt timestamps: " + ", ".join(abrupt_7d))
if len(abrupt_24h) >= max_24h or len(abrupt_7d) >= max_7d:
    print("FAIL: repeated abrupt reboots without preceding shutdown", file=sys.stderr)
    sys.exit(1)
' "$MAX_24H" "$MAX_7D" "$NOW_EPOCH" <<<"$last_out"
then
  failed=1
fi

# 2. PMU under-voltage / power-reset fault logs (kernel and DumpPanic only, last 24h; fail closed on read error)
log_rc=0
log_raw=$(log show --last 24h \
  --predicate '(process == "kernel" OR process == "DumpPanic") AND (eventMessage CONTAINS "vddmain_uvlo" OR eventMessage CONTAINS "por_warn")' \
  --style compact </dev/null 2>&1) || log_rc=$?
if [ "$log_rc" -ne 0 ]; then
  echo "FAIL: unable to query unified log for PMU faults (log show exited $log_rc)" >&2
  failed=1
else
  pmu_out=$(printf '%s\n' "$log_raw" | awk '!/^Filtering the log data using / && !/^Timestamp / && /(vddmain_uvlo|por_warn)/' || true)
  if [ -n "$pmu_out" ]; then
    echo "FAIL: PMU under-voltage / hardware fault detected in last 24h:" >&2
    printf '%s\n' "$pmu_out" | tail -n 10 >&2
    failed=1
  else
    echo "[hw-check] PMU under-voltage / fault logs (24h): none"
  fi
fi

# 3. Kernel panic reports in DiagnosticReports (last 7d; -c avoids Bash 3.2 heredoc-in-$() bug)
panics=$("$PY" -c '
import os, sys, time
diag_dir = sys.argv[1]
now = float(sys.argv[2]) if sys.argv[2] else time.time()
cutoff = now - 7 * 86400
if os.path.isdir(diag_dir):
    for name in sorted(os.listdir(diag_dir)):
        if not (name.endswith(".panic") or (name.startswith("panic-full-") and name.endswith(".ips"))):
            continue
        p = os.path.join(diag_dir, name)
        try:
            st = os.stat(p)
        except OSError:
            continue
        if st.st_mtime >= cutoff:
            print(name)
' "$DIAG_DIR" "$NOW_EPOCH" </dev/null)
if [ -n "$panics" ]; then
  echo "FAIL: kernel panic reports found in ${DIAG_DIR} (last 7d):" >&2
  printf '%s\n' "$panics" >&2
  failed=1
else
  echo "[hw-check] kernel panics (7d): none"
fi

# 4. Thermal throttling via pmset -g therm (fail closed if pmset fails)
pmset_rc=0
therm_out=$(pmset -g therm </dev/null 2>&1) || pmset_rc=$?
if [ "$pmset_rc" -ne 0 ]; then
  echo "FAIL: unable to read thermal state (pmset exited $pmset_rc)" >&2
  failed=1
else
  speed_limit=$(printf '%s\n' "$therm_out" | awk '/CPU_Speed_Limit/ { for (i=1; i<=NF; i++) if ($i ~ /^[0-9]+$/) { print $i; exit } }' || true)
  if [ -n "$speed_limit" ] && [ "$((10#$speed_limit))" -lt 100 ]; then
    echo "FAIL: CPU thermal throttling active (CPU_Speed_Limit=${speed_limit} < 100)" >&2
    failed=1
  else
    echo "[hw-check] thermal state: ok (CPU_Speed_Limit=${speed_limit:-100})"
  fi
fi

if [ "$failed" -ne 0 ]; then
  echo "HW_CHECK_FAILED" >&2
  exit 1
fi
echo "HW_CHECK_OK"
