#!/usr/bin/env bash
#
# bare-metal-runners -- keep the `bare-metal` label on exactly the dolphin-labs-hq Mac runners that are not virtual
# machines, and on no other runner (#1245).
#
#   scripts/bare-metal-runners.sh            check, and add or remove the label where it is wrong
#   scripts/bare-metal-runners.sh --dry-run  print what it would change, change nothing
#
# Why: in the Mac CI VMs (the mini's `ci` VM with mini-3 and mini-4, and the MacBook's `kidsports-ci` with
# macbook-kidsports-1) WebKit's GPU process hangs as it starts, in VideoToolbox's paravirtualization set-up
# (IOServiceOpen), and WebKit ends the page after three kills in 30 s (#1150, dolphin-labs#3979). A job that needs a live
# WebKit page asks for [self-hosted, macOS, bare-metal]: runs-on cannot exclude a label, so only a label the VMs never
# carry can keep it off them.
#
# The holders:
#   macrun-unit-06   a rented MacRun M6, the machine itself (no VM); registered by hand (simulator-listeners.sh).
#   macrun-unit-17   a second rented MacRun M6, the machine itself (no VM); registered by hand (simulator-listeners.sh).
# A runner that carries `tart-vm` (scripts/mac-vm-setup.sh gives it to every runner it registers) is refused as a holder.
# A new bare-metal Mac joins HOLDERS here; a VM never does.
#
# It only labels: it never registers, replaces or removes a runner. Re-registering a runner with `config.sh --replace`
# resets its labels, so run this again after one. Needs a gh login with the admin:org scope.
set -euo pipefail

CI_ORG=dolphin-labs-hq
LABEL=bare-metal
HOLDERS=(macrun-unit-06 macrun-unit-17)

DRY=""
case "${1:-}" in
  "") ;;
  --dry-run) DRY=1 ;;
  *) echo "usage: bare-metal-runners.sh [--dry-run]" >&2; exit 2 ;;
esac

# id, name, whether it holds the label, whether it is a VM (tart-vm), one runner a line.
runners=$(gh api --paginate "orgs/$CI_ORG/actions/runners?per_page=100" --jq "
  .runners[] | [.id, .name, any(.labels[]; (.name | ascii_downcase) == \"$LABEL\"),
                any(.labels[]; (.name | ascii_downcase) == \"tart-vm\")] | @tsv")

is_holder() { local n; for n in "${HOLDERS[@]}"; do [[ $n == "$1" ]] && return 0; done; return 1; }
act() { # act <what> <gh api args...>
  echo "   $1"
  [ -n "$DRY" ] || gh api "${@:2}" --silent
}

# Every holder first, so a missing one or a VM changes nothing.
for name in "${HOLDERS[@]}"; do
  count=$(awk -F'\t' -v n="$name" '$2 == n' <<<"$runners" | wc -l | tr -d ' ')
  [[ $count == 1 ]] || { echo "$name is registered $count times in $CI_ORG, not once" >&2; exit 1; }
  vm=$(awk -F'\t' -v n="$name" '$2 == n {print $4}' <<<"$runners")
  [[ $vm == false ]] || { echo "$name carries tart-vm: a VM never gets $LABEL" >&2; exit 1; }
done

changed=0
while IFS=$'\t' read -r id name holds _vm; do
  [[ -n $id ]] || continue
  [[ $id =~ ^[1-9][0-9]*$ ]] || { echo "unexpected runner id $id" >&2; exit 1; }
  if is_holder "$name" && [[ $holds == false ]]; then
    act "$name: add $LABEL" -X POST "orgs/$CI_ORG/actions/runners/$id/labels" -f "labels[]=$LABEL"
    changed=1
  elif ! is_holder "$name" && [[ $holds == true ]]; then
    act "$name: remove $LABEL (not a bare-metal Mac)" -X DELETE "orgs/$CI_ORG/actions/runners/$id/labels/$LABEL"
    changed=1
  fi
done <<<"$runners"
[[ $changed == 1 ]] || echo "   $LABEL: on ${HOLDERS[*]} and no other runner, as it should be"
