#!/usr/bin/env bash
# macrun-hw-check.sh -- read-only hardware health check for macOS CI runners (#1768).
#
# Detects broken Mac hardware before promoting a unit into the CI pool or when a
# flapping/busy-drop alarm fires:
#   1. Abrupt restarts (`last reboot` entries with no preceding `shutdown` within 15m):
#      fails if >= MACRUN_HW_MAX_ABRUPT_24H (default 2) in 24h or >= MACRUN_HW_MAX_ABRUPT_7D (default 3) in 7d.
#   2. PMU under-voltage / hardware fault logs (`AppleSPMIPMU` / `DumpPanic` in last 24h:
#      `vddmain_uvlo`, `por_warn`, `pmu fault`). Scoped to kernel/DumpPanic processes so
#      previous `log show` invocations never self-match.
#   3. Recent kernel panic reports (`*.panic`, `panic-full-*.ips`) in DiagnosticReports (last 7d).
#   4. Active thermal throttling (`pmset -g therm` `CPU_Speed_Limit < 100`).
#
# Exits 0 if healthy, 1 if any hardware fault is detected, 2 on invalid config.
set -euo pipefail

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

# 1. Abrupt restarts via `last reboot`
last_out=$(last reboot 2>/dev/null || true)
if ! "$PY" -c '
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
pat = re.compile(r"^(reboot|shutdown)\b.*?\b(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)\s+([A-Z][a-z]{2})\s+(\d{1,2})\s+(\d{2}:\d{2})\b")
events = []
for line in sys.stdin:
    m = pat.search(line.strip())
    if not m:
        continue
    kind, mon, day, hm = m.groups()
    try:
        dt = datetime.datetime.strptime(f"{now.year} {mon} {int(day):02d} {hm}", "%Y %b %d %H:%M")
    except ValueError:
        continue
    # Handle Dec -> Jan year rollover (entries > 2 days in the future belong to prior year)
    if dt - now > datetime.timedelta(days=2):
        dt = dt.replace(year=now.year - 1)
    events.append((kind, dt, line.strip()))

shutdowns = [dt for kind, dt, _ in events if kind == "shutdown"]
abrupt_24h = []
abrupt_7d = []
for kind, dt, raw in events:
    if kind != "reboot":
        continue
    age = now - dt
    if age < datetime.timedelta(0) or age > datetime.timedelta(days=7):
        continue
    # Clean reboot has a shutdown within 15 minutes before (or same minute as) the reboot
    clean = any(datetime.timedelta(minutes=-1) <= (dt - s) <= datetime.timedelta(minutes=15) for s in shutdowns)
    if not clean:
        abrupt_7d.append(dt.strftime("%Y-%m-%d %H:%M"))
        if age <= datetime.timedelta(hours=24):
            abrupt_24h.append(dt.strftime("%Y-%m-%d %H:%M"))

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

# 2. PMU under-voltage / hardware fault logs (kernel and DumpPanic only, last 24h)
pmu_out=$(log show --last 24h \
  --predicate '(process == "kernel" OR process == "DumpPanic") AND (eventMessage CONTAINS "vddmain_uvlo" OR eventMessage CONTAINS "por_warn" OR eventMessage CONTAINS "pmu fault")' \
  --style compact 2>/dev/null | grep -E 'vddmain_uvlo|por_warn|pmu fault' || true)
if [ -n "$pmu_out" ]; then
  echo "FAIL: PMU under-voltage / hardware fault detected in last 24h:" >&2
  printf '%s\n' "$pmu_out" | tail -n 10 >&2
  failed=1
else
  echo "[hw-check] PMU under-voltage / fault logs (24h): none"
fi

# 3. Kernel panic reports in DiagnosticReports (last 7d)
panics=$("$PY" - "$DIAG_DIR" "$NOW_EPOCH" <<'PY'
import os, sys, time
diag_dir = sys.argv[1]
now = float(sys.argv[2]) if sys.argv[2] else time.time()
cutoff = now - 7 * 86400
hits = []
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
            hits.append(name)
for h in hits:
    print(h)
PY
)
if [ -n "$panics" ]; then
  echo "FAIL: kernel panic reports found in ${DIAG_DIR} (last 7d):" >&2
  printf '%s\n' "$panics" >&2
  failed=1
else
  echo "[hw-check] kernel panics (7d): none"
fi

# 4. Thermal throttling via pmset -g therm
therm_out=$(pmset -g therm 2>/dev/null || true)
speed_limit=$(printf '%s\n' "$therm_out" | awk '/CPU_Speed_Limit/ { for (i=1; i<=NF; i++) if ($i ~ /^[0-9]+$/) { print $i; exit } }' || true)
if [ -n "$speed_limit" ] && [ "$((10#$speed_limit))" -lt 100 ]; then
  echo "FAIL: CPU thermal throttling active (CPU_Speed_Limit=${speed_limit} < 100)" >&2
  failed=1
else
  echo "[hw-check] thermal state: ok (CPU_Speed_Limit=${speed_limit:-100})"
fi

if [ "$failed" -ne 0 ]; then
  echo "HW_CHECK_FAILED" >&2
  exit 1
fi
echo "HW_CHECK_OK"
