#!/usr/bin/env bash
# Says beforehand that Family's protections will be changed, so that the owner's message reads "Expected" (family-watch.tf).
#   scripts/family-announce.sh "<what will change, in plain words, with the pull request>" [minutes, at most 120; 30 without]
#   scripts/family-announce.sh --clear
# Run it on the jumpbox right before an apply that changes a rule on one of Family's accounts, or one of their roles.
set -euo pipefail
name=/security/family-watch/announced
if [ "${1:-}" = --clear ] && [ "$#" -eq 1 ]; then
  what='' minutes=0
else
  what=${1:-} minutes=${2:-30}
  [ "$#" -ge 1 ] && [ "$#" -le 2 ] && [ "${#what}" -ge 10 ] && [ "${#what}" -le 200 ] ||
    { echo "Usage: $0 \"<what will change, 10 to 200 characters>\" [minutes] | --clear" >&2; exit 64; }
  [[ $minutes =~ ^[0-9]{1,3}$ ]] && [ "$minutes" -ge 1 ] && [ "$minutes" -le 120 ] ||
    { echo "$0: minutes are from 1 to 120" >&2; exit 64; }
fi
now=$(date -u +%s)
stamp() { date -u -d "@$1" +%Y-%m-%dT%H:%M:%SZ; }
value=$(jq -cn --arg what "$what" --arg from "$(stamp "$now")" --arg until "$(stamp "$((now + 10#$minutes * 60))")" \
  '{what: $what, from: $from, until: $until}')
aws ssm put-parameter --region us-west-1 --name "$name" --type String --overwrite --value "$value" >/dev/null
[ -n "$what" ] && echo "Announced for $minutes minutes: $what" || echo "Nothing is announced now."
