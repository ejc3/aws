#!/bin/bash
# macrun-fseventsd-guard -- restart macOS fseventsd if its resident or compressed memory
# footprint grows past THRESHOLD_MIB (default 512 MiB).
#
# Context: ejc3/aws#1725. On long-running macOS CI runners, fseventsd can leak
# gigabytes of RSS + compressed memory (19 GiB observed on macrun-unit-06 after
# 22 days uptime), starving iOS Simulators on 16 GiB hosts. launchd respawns
# com.apple.fseventsd automatically within a second without interrupting running
# xcodebuild or Simulator processes.
set -euo pipefail

THRESHOLD_MIB=${FSEVENTSD_GUARD_MAX_MIB:-512}
LOG_FILE=${FSEVENTSD_GUARD_LOG:-/var/log/fseventsd-guard.log}

if [[ ! $THRESHOLD_MIB =~ ^[0-9]+$ ]] || [ "$((10#$THRESHOLD_MIB))" -le 0 ]; then
  echo "fseventsd-guard: invalid FSEVENTSD_GUARD_MAX_MIB='$THRESHOLD_MIB' (expected positive integer)" >&2
  exit 2
fi
THRESHOLD_MIB=$((10#$THRESHOLD_MIB))

# Parse a macOS `top` memory size token (e.g. 3824K, 512M, 4.6G, 15G+, 0B) to MiB (integer).
to_mib() {
  LC_ALL=C awk -v tok="$1" 'BEGIN {
    sub(/[+-]$/, "", tok)
    if (tok ~ /^[0-9]+(\.[0-9]+)?[Bb]?$/) { sub(/[Bb]$/, "", tok); printf "%d\n", tok / 1048576; exit }
    if (tok ~ /^[0-9]+(\.[0-9]+)?[Kk]$/)  { sub(/[Kk]$/, "", tok); printf "%d\n", tok / 1024; exit }
    if (tok ~ /^[0-9]+(\.[0-9]+)?[Mm]$/)  { sub(/[Mm]$/, "", tok); printf "%d\n", tok; exit }
    if (tok ~ /^[0-9]+(\.[0-9]+)?[Gg]$/)  { sub(/[Gg]$/, "", tok); printf "%d\n", tok * 1024; exit }
    if (tok ~ /^[0-9]+(\.[0-9]+)?[Tt]$/)  { sub(/[Tt]$/, "", tok); printf "%d\n", tok * 1048576; exit }
    print 0
  }'
}

pid=$(pgrep -u 0 -x fseventsd | head -n 1 || true)
[[ $pid =~ ^[0-9]+$ ]] || exit 0

rss_kib=$(ps -p "$pid" -o rss= 2>/dev/null | tr -d '[:space:]' || true)
[[ $rss_kib =~ ^[0-9]+$ ]] || rss_kib=0
rss_mib=$(( 10#$rss_kib / 1024 ))

# top reports MEM (physical footprint) and CMPRS (compressed pages); a leak can live
# mostly in the compressor (e.g. 4.6G MEM + 15G CMPRS on macrun-unit-06).
top_row=$(top -l 1 -pid "$pid" -stats pid,mem,cmprs 2>/dev/null | awk -v p="$pid" '$1 == p { print $2, $3; exit }' || true)
mem_tok=$(awk '{print $1}' <<<"$top_row")
cmprs_tok=$(awk '{print $2}' <<<"$top_row")
mem_mib=$(to_mib "${mem_tok:-0B}")
cmprs_mib=$(to_mib "${cmprs_tok:-0B}")
total_mib=$(( mem_mib + cmprs_mib ))

peak_mib=$rss_mib
[ "$total_mib" -gt "$peak_mib" ] && peak_mib=$total_mib

if [ "$peak_mib" -ge "$THRESHOLD_MIB" ]; then
  ts=$(date -u +%Y-%m-%dT%H:%M:%SZ)
  msg="$ts fseventsd-guard: restarting fseventsd (pid=$pid rss=${rss_mib}MiB mem=${mem_tok:-?} cmprs=${cmprs_tok:-?} peak=${peak_mib}MiB >= ${THRESHOLD_MIB}MiB)"
  printf '%s\n' "$msg" >> "$LOG_FILE" 2>/dev/null || true
  logger -t fseventsd-guard "$msg" 2>/dev/null || true
  kill -TERM "$pid" 2>/dev/null || true
fi
