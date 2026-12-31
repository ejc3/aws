#!/usr/bin/env bash
#
# simulator-listeners -- keep the Mac runners' shared labels (ios-simulator, ios-pool, ios-queue, ios-fast, ios-audio; MANAGED below)
# on exactly the runners listed for each across dolphin-labs-hq, and on no other runner. ios-simulator marks the runners
# that take iPhone simulator test jobs, one in each Mac's CI VM.
#
#   scripts/simulator-listeners.sh            check, and add or remove each managed label where it is wrong
#   scripts/simulator-listeners.sh --dry-run  print what it would change, change nothing
#
# It takes a wrong label away at once. It gives one only to a Mac that dolphin-labs' mac-ready.yml has passed for that
# label on `main` in the last 24 hours: otherwise it starts that check, a few minutes on the Mac itself, and exits 3;
# run it again when the check is over. A Mac without what a label's jobs need fails them in seconds, so it is free
# again at once and takes the next: macrun-unit-17 failed 8 in its first hour (#1468). The check also fails a Mac whose
# selected Xcode is not the one dolphin-labs' workflows name, so a listed Mac on another Xcode keeps the labels it has
# and gets a lost one back only once its Xcode is that one.
#
# The listeners (owner, 2026-11-27: "MacBook Pro can be used for Mac testing", dolphin-labs #2650):
#   mini-4               the Mac mini's CI VM `ci` (scripts/mac-vm-setup.sh), which also keeps `mini-simulator`
# ios-queue is what dolphin-labs' merge queue batches ask for. Every Mac that serves its CI carries it (2026-12-30: with it
# on the mini's two runners alone, two batches' swift tests waited over an hour while another Mac stood idle). mini-3
# carries it without ios-pool, so one runner is always the batches' own.
#
#   mini-3               the same VM's other runner, reserved for dolphin-labs' merge queue batches (`ios-queue`). It
#                        carries no `ios-pool`, so no pull request's pool job takes it and a batch never waits behind
#                        one (mac-vm-setup.sh, QUEUE_RUNNER; the owner kept the reservation on 2026-12-14). Family's and
#                        Costume Party's Mac jobs, which ask for this label alone, do take it (owner, 2026-11-29: "We
#                        have other runners!"). Not #1150: the WebKit hang found there is in every Tart VM, and jobs
#                        that need WebKit ask for `bare-metal`.
#   macbook-kidsports-1  the MacBook's pool VM `kidsports-ci` (kid-sports-highlights scripts/ci-vm.sh, under
#                        TART_HOME=/Volumes/Scratch/.tart-kidsports), its own user `admin`, never the owner's session.
#                        Out of the pool from 2026-12-06 to 2026-12-14 (#1285: its data volume filled and it took jobs
#                        without starting a step); back once its VM was restarted and cleaned (dolphin-labs #6312), with
#                        mac-vm-setup.sh kidsports-ci --simulator-slots installing the hourly disk cleaner that VM never
#                        had. Retired from heavyweight `ios-pool` jobs on 2026-12-14 (#1374: 4 vCPU, 8 GB RAM, slow USB
#                        flash disk, Xcode 27A9275), then returned to `ios-pool` and `ios-queue` on 2026-12-31 (owner)
#                        after moving `/Volumes/Scratch` to the new 2 TB NVMe SSD with 6 vCPU, 16 GB RAM, Xcode 27B52
#                        and the iOS 26.5 simulator runtime.
#   macrun-unit-06       a rented MacRun M6 (owner, 2026-11-29; 12 cores, 16 GB, Xcode 27.2, iOS 26.5 and 27.2
#                        simulators), on MacRun's private Tailscale network, shared to the owner's tailnet one way (it
#                        cannot start connections into it). Registered by hand on the machine itself (its own user
#                        `runner`, the service actions.runner.dolphin-labs-hq.macrun-unit-06) with ios-pool and this label.
#                        It also carries ios-audio (#1288, its simulator plays sound) and ios-fast (#1290, fast enough
#                        for a merge-queue batch's UI part), both kept by MANAGED below; mac-vm-setup.sh gives mini-4
#                        the same two.
#   macrun-unit-17       a second rented MacRun M6 (owner, 2026-12-22; 12 cores, 16 GB, macOS 27.2.1, Xcode 27.3,
#                        iOS 27.2 and 27.3 simulators), same Tailscale-shared setup and labels as macrun-unit-06.
#   air-1                the MacBook Air's VM `air-ci` (mac-vm-setup.sh; 6 vCPU, 18 GB RAM, internal NVMe, Xcode 27B52,
#                        iOS 26.5): carries both `ios-simulator` and `ios-pool` (owner, 2026-12-14, replacing
#                        macbook-kidsports-1 in `ios-pool` after #1374/#1375). It replaced air-sign-1, the signing
#                        runner of dolphin-labs #1891, which never signed anything.
# Each runner runs one job at a time, so six listeners take six simulator jobs at once, two of them in the mini's VM.
#
# It only labels: it never registers, replaces or removes a runner, and needs no registration token. A listener that
# is not registered stops it with an error (register it where its VM is made). Re-registering a runner with
# `config.sh --replace` resets its labels, so run this again after one (mac-vm-setup.sh --runners gives mini-3 and
# mini-4 theirs itself, unchecked). Needs a gh login with the admin:org scope (gh auth refresh -h github.com -s
# admin:org) that may also run dolphin-labs' workflows.
set -euo pipefail

CI_ORG=dolphin-labs-hq
CHECK="repos/$CI_ORG/dolphin-labs/actions/workflows/mac-ready.yml"
# Each managed label and exactly the runners that carry it (#1364). These five are the labels that were added by hand
# through the runner-labels API, or that a re-registration made elsewhere can drop, so one list here keeps them: a
# label below is added to each runner named and removed from every other runner in the organization. Labels not named
# here (gww-ios, tart-vm, mini, macbook, bare-metal, ...) are never touched. mini-3's and mini-4's must agree
# with what scripts/mac-vm-setup.sh registers them with (scripts/test-simulator-listeners.py checks it).
# Plain words, not an associative array: a Mac's /bin/bash is 3.2.
MANAGED=(
  "ios-simulator:mini-4 mini-3 macbook-kidsports-1 macrun-unit-06 macrun-unit-17 air-1"
  "ios-pool:mini-4 macbook-kidsports-1 macrun-unit-06 macrun-unit-17 air-1"
  "ios-queue:mini-4 mini-3 macbook-kidsports-1 macrun-unit-06 macrun-unit-17 air-1"
  "ios-fast:mini-4 mini-3 macrun-unit-06 macrun-unit-17"
  "ios-audio:mini-4 macrun-unit-06 macrun-unit-17"
)

DRY=""
case "${1:-}" in
  "") ;;
  --dry-run) DRY=1 ;;
  *) echo "usage: simulator-listeners.sh [--dry-run]" >&2; exit 2 ;;
esac

# id, name and its labels (lower case, comma-joined), one runner a line.
runners=$(gh api --paginate "orgs/$CI_ORG/actions/runners?per_page=100" --jq '
  .runners[] | [.id, .name, ([.labels[].name | ascii_downcase] | join(","))] | @tsv')

act() { # act <what> <gh api args...>
  echo "   $1"
  [ -n "$DRY" ] || gh api "${@:2}" --silent
}

# ready <runner id> <name> <its labels> <label>: whether the Mac passed its check for the label; starts one if not.
# A run is found by its title, "mac ready <name> <label>", as mac-ready.yml's run-name writes it; the newest counts.
# Called in a condition, where `set -e` does not act, so each call to GitHub says itself that it failed.
checks=""
waiting=0
named=" "
stop() { echo "$*; no label was given" >&2; exit 1; }
ready() {
  local id=$1 name=$2 labels=$3 label=$4 state="" recent="" url=""
  if [[ -z $checks ]]; then
    checks=$(gh api "$CHECK/runs?branch=main&event=workflow_dispatch&per_page=100" --jq '
      .workflow_runs[] | [.display_title, (if .status == "completed" then .conclusion else "running" end),
        (now - (.created_at | fromdateiso8601) < 86400), .html_url] | @tsv') \
      || stop "GitHub did not list the checks of mac-ready.yml"
    checks+=$'\n'
  fi
  IFS=$'\t' read -r _ state recent url < <(awk -F'\t' -v t="mac ready $name $label" '$1 == t { print; exit }' <<<"$checks") || true
  [[ $state == success && $recent == true ]] && return 0
  waiting=1
  # The check asks for the Mac by a label with its own name. First of all: a Mac registered again while its check waits has
  # lost it, and that check would never find it.
  if [[ ",$labels," != *",$name,"* && $named != *" $name "* ]]; then
    act "$name: add its own name as a label" -X POST "orgs/$CI_ORG/actions/runners/$id/labels" -f "labels[]=$name" \
      || stop "$name could not be given its own name as a label"
    named+="$name "
  fi
  if [[ $state == running ]]; then
    echo "   $name: no $label yet, its check has not ended: $url"
    return 1
  fi
  [[ -z $state || $state == success ]] || echo "   $name: its last check for $label ended in $state: $url"
  act "$name: no $label yet, check it first" -X POST "$CHECK/dispatches" -f ref=main -f "inputs[runner]=$name" -f "inputs[label]=$label" \
    || stop "the check of $name for $label could not be started"
  return 1
}

# Every named runner first, so a missing or doubled one changes nothing.
for entry in "${MANAGED[@]}"; do
  for name in ${entry#*:}; do
    count=$(awk -F'\t' -v n="$name" '$2 == n' <<<"$runners" | wc -l | tr -d ' ')
    [[ $count == 1 ]] || { echo "$name is registered $count times in $CI_ORG, not once: register it where its VM is made" >&2; exit 1; }
  done
done

# wrong <entry of MANAGED>: a line for each runner whose label is wrong, "add" or "remove" before its row of $runners.
wrong() {
  local holders=" ${1#*:} " label=${1%%:*} id name labels holds
  while IFS=$'\t' read -r id name labels; do
    [[ -n $id ]] || continue
    [[ $id =~ ^[1-9][0-9]*$ ]] || { echo "unexpected runner id $id" >&2; return 1; }
    holds=false
    [[ ",$labels," == *",$label,"* ]] && holds=true
    if [[ $holders == *" $name "* && $holds == false ]]; then
      printf 'add\t%s\t%s\t%s\n' "$id" "$name" "$labels"
    elif [[ $holders != *" $name "* && $holds == true ]]; then
      printf 'remove\t%s\t%s\t%s\n' "$id" "$name" "$labels"
    fi
  done <<<"$runners"
}

# Every wrong label goes before one is given: a check that cannot be started stops the giving, never the taking away.
for what in remove add; do
  for entry in "${MANAGED[@]}"; do
    label=${entry%%:*}
    rows=$(wrong "$entry")
    [[ -n $rows || $what == add ]] || echo "   $label: on ${entry#*:} and no other runner, as it should be"
    while IFS=$'\t' read -r todo id name labels; do
      [[ $todo == "$what" ]] || continue
      if [[ $what == remove ]]; then
        act "$name: remove $label (not listed for it)" -X DELETE "orgs/$CI_ORG/actions/runners/$id/labels/$label"
      else
        ready "$id" "$name" "$labels" "$label" || continue
        act "$name: add $label" -X POST "orgs/$CI_ORG/actions/runners/$id/labels" -f "labels[]=$label"
      fi
    done <<<"$rows"
  done
done

if [[ $waiting == 1 ]]; then
  echo "Not every label is on yet: run this again when the checks above are over." >&2
  exit 3
fi
