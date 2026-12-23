#!/usr/bin/env bash
#
# mac-tart-upgrade -- move the Mac mini's CI VM to the Tart pinned below, or back to the one before. RESTARTS THE CI VM.
#
#   scripts/mac-tart-upgrade.sh mini --check     what runs now and whether this is a quiet moment; changes nothing
#   scripts/mac-tart-upgrade.sh mini             upgrade
#   scripts/mac-tart-upgrade.sh mini --back      the version before, kept beside it as ~/Applications/tart-previous.app
#
# Why: in Tart before 2.42.0 each `tart exec` leaves a connection open in the VM's process for good, and the process ends
# when it can open no more (dolphin-labs-hq/dolphin-labs#7964). 2.42.0 closes them (cirruslabs/tart#1411). Not 2.43.0: there
# `tart exec -i` drops a long input (cirruslabs/tart#1492), which mac-vm-setup.sh copies Xcode with.
#
# Never during a CI job or a build: it exits 75 with nothing changed when a job runs in the VM or a build holds one of the
# mini's slots. It then takes the VM's runners off the queue, looks once more for a job they took meanwhile (and puts them
# back if there is one), and only then swaps Tart, shuts the guest down and lets launchd start it again. The runners start
# with the guest. The skevh VM is left running on the old version until its own next restart.
set -euo pipefail

VERSION=2.42.0
SHA256=a95dda214b5f676298430d665a8174992e6b300dd20c653385b60481ae819ddf
TEAM=9M2P8L4D89 # Cirrus Labs

usage() { sed -n '3,8p' "$0" >&2; exit 2; }
[ $# -ge 1 ] && [ $# -le 2 ] || usage
HOST=$1
MODE=${2:---upgrade}
case "$MODE" in --upgrade | --check | --back) ;; *) usage ;; esac

ssh -o BatchMode=yes -o ConnectTimeout=10 "$HOST" /bin/bash -s -- "$MODE" "$VERSION" "$SHA256" "$TEAM" <<'REMOTE'
set -euo pipefail
MODE=$1 VERSION=$2 SHA256=$3 TEAM=$4
APPS="$HOME/Applications"
TART="$APPS/tart.app/Contents/MacOS/tart"
OLD="$APPS/tart-previous.app"
LAUNCHD="gui/$(id -u)/com.ejcampbell.tart.ci"
WAIT=${TART_UPGRADE_WAIT:-300}    # seconds for the guest to go down, and again for it to answer

guest() { "$TART" exec ci /bin/zsh -c "$1" </dev/null; }
vm_pid() { launchctl print "$LAUNCHD" 2>/dev/null | awk '$1 == "pid" { print $3; exit }'; }
sockets() { lsof -nP -p "$(vm_pid)" 2>/dev/null | grep -c unix || true; }
# "none", "job", or nothing when the guest does not answer: only "none" is quiet.
ci_job() { guest 'if ps -axo command= | grep -q "[/]Runner\.Worker "; then echo job; else echo none; fi' 2>/dev/null || true; }
runners() { # off | on: the queue's jobs. One taken off is unloaded, so ci-runner-keepalive leaves it alone.
  local verb='bootout gui/$(id -u)/${p:t:r}'
  [ "$1" = off ] || verb='bootstrap gui/$(id -u) $p'
  guest "for p in ~/Library/LaunchAgents/actions.runner.*.plist; do launchctl $verb 2>/dev/null; done; true"
}
busy() { echo "not now: $1. Nothing was changed." >&2; exit 75; }

echo "tart $("$TART" --version), VM process $(vm_pid), $(sockets) sockets open in it"
builds=$("$HOME/.local/bin/mac-build" --status) || { echo "mac-build --status failed" >&2; exit 1; }
printf '%s\n' "$builds" | sed 's/^/  /' | cut -c1-120
if printf '%s\n' "$builds" | grep -Eq '^slot [0-9]+: pid '; then busy "a build holds a slot"; fi
case "$(ci_job)" in
  none) ;;
  job) busy "a CI job runs in the VM" ;;
  *) busy "the VM does not say whether a CI job runs" ;;
esac
echo "quiet: no build, no CI job"
[ "$MODE" != --check ] || exit 0

new=
if [ "$MODE" = --upgrade ]; then
  [ "$("$TART" --version)" != "$VERSION" ] || { echo "tart is $VERSION already"; exit 0; }
  new=$(mktemp -d "$APPS/tart-new.XXXXXX")
  trap 'rm -rf -- "$new"' EXIT
  curl -fsSL -o "$new/tart.tar.gz" "https://github.com/cirruslabs/tart/releases/download/$VERSION/tart.tar.gz"
  echo "$SHA256  $new/tart.tar.gz" | shasum -a 256 -c - >/dev/null
  tar -C "$new" -xzf "$new/tart.tar.gz"
  codesign --verify --deep --strict "$new/tart.app"
  codesign -dv "$new/tart.app" 2>&1 | grep -qx "TeamIdentifier=$TEAM"
  [ "$("$new/tart.app/Contents/MacOS/tart" --version)" = "$VERSION" ]
else
  [ -d "$OLD" ] || { echo "no $OLD to go back to" >&2; exit 1; }
fi

runners off
if [ "$(ci_job)" != none ]; then runners on; busy "a CI job started meanwhile, or the VM stopped answering"; fi

before=$(vm_pid)
if [ -n "$new" ]; then
  [ ! -d "$OLD" ] || mv "$OLD" "$new/older.app"
  mv "$APPS/tart.app" "$OLD"
  mv "$new/tart.app" "$APPS/tart.app"
else
  mv "$APPS/tart.app" "$APPS/tart-swap.app"
  mv "$OLD" "$APPS/tart.app"
  mv "$APPS/tart-swap.app" "$OLD"
fi
echo "tart is $("$TART" --version) now; shutting the guest down"
# Through the Tart the VM was started with, which is $OLD now.
"$OLD/Contents/MacOS/tart" exec ci /bin/zsh -c 'sudo -n /sbin/shutdown -h now' </dev/null >/dev/null 2>&1 || true
end=$((SECONDS + WAIT))
while kill -0 "$before" 2>/dev/null; do
  if [ $SECONDS -ge $end ]; then echo "the guest did not go down in $WAIT s: stopping it"; "$TART" stop ci --timeout 30 || true; break; fi
  sleep 1
done
end=$((SECONDS + WAIT))
until now=$(vm_pid) && [ -n "$now" ] && [ "$now" != "$before" ] && [ "$(ci_job)" != "" ]; do
  if [ $SECONDS -ge $end ]; then
    echo "the VM has not answered in $WAIT s. See ~/Library/Logs/com.ejcampbell.tart.ci.log; the way back is --back." >&2
    exit 1
  fi
  sleep 3
done
guest 'for i in {1..60}; do
    up=1; for p in ~/Library/LaunchAgents/actions.runner.*.plist; do launchctl print gui/$(id -u)/${p:t:r} 2>/dev/null | grep -q "state = running" || up=; done
    [ -n "$up" ] && exit 0; sleep 2
  done; exit 1' || { echo "a runner in the VM is not running" >&2; exit 1; }
a=$(sockets); for i in 1 2 3 4 5 6 7 8 9 10; do guest true; done; b=$(sockets)
echo "the VM answers and its runners run. Sockets: $a, and $b after 10 calls"
[ "$MODE" = --back ] || [ $((b - a)) -lt 5 ] || { echo "the calls still leave sockets open" >&2; exit 1; }
REMOTE
