#!/usr/bin/env bash
#
# mac-tart-upgrade -- move the Mac mini's CI VM to the Tart pinned below, or back to the one before. RESTARTS THE CI VM.
#
#   scripts/mac-tart-upgrade.sh mini --check     what runs now and whether this is a quiet moment; changes nothing
#   scripts/mac-tart-upgrade.sh mini             upgrade
#   scripts/mac-tart-upgrade.sh mini --back      the version before, kept beside it as ~/Applications/tart-previous.app
#   scripts/mac-tart-upgrade.sh mini --back-from-silent     the same, for a VM that no longer answers
#
# Why: in Tart before 2.42.0 each `tart exec` leaves a connection open in the VM's process, for about two hours as seen
# here, and the process ends when it can open no more (dolphin-labs-hq/dolphin-labs#7964). 2.42.0 closes it at once
# (cirruslabs/tart#1411). Not 2.43.0: there `tart exec -i` drops a long input (cirruslabs/tart#1492), which
# mac-vm-setup.sh copies Xcode with.
#
# Never during a CI job or a build: it exits 75 with nothing changed when a job runs in the VM, a build holds one of the
# mini's slots, or the VM gives no answer. The new version is downloaded and checked before that look, and the look and
# taking the VM's runners off the queue are one command in the guest: only a job that starts in that same instant is lost.
# Then it swaps Tart, shuts the guest down, and launchd starts it again, its runners with it. The work goes on when the
# connection drops (its log is on the mini), and a second run finishes a first one that stopped halfway.
#
# When the VM does not answer after the upgrade, --back refuses, since nobody can say whether a job runs in it.
# --back-from-silent asks the VM nothing and ends it as it is, a job in it included.
#
# The skevh VM is left running on the old version until its own next restart.
set -euo pipefail

VERSION=2.42.0
SHA256=a95dda214b5f676298430d665a8174992e6b300dd20c653385b60481ae819ddf
TEAM=9M2P8L4D89 # Cirrus Labs

usage() { sed -n '3,8p' "$0" >&2; exit 2; }
[ $# -ge 1 ] && [ $# -le 2 ] || usage
HOST=$1
MODE=${2:---upgrade}
case "$MODE" in --upgrade | --check | --back | --back-from-silent) ;; *) usage ;; esac

ssh -o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=15 "$HOST" /bin/bash -s -- "$MODE" "$VERSION" "$SHA256" "$TEAM" <<'REMOTE'
{ # read whole before any of it runs
IFS= read -r -d '' WORK <<'WORK' || true
set -euo pipefail
MODE=$1 VERSION=$2 SHA256=$3 TEAM=$4
APPS="$HOME/Applications"
APP="$APPS/tart.app"
OLD="$APPS/tart-previous.app"
BIN=Contents/MacOS/tart
LAUNCHD="gui/$(id -u)/com.ejcampbell.tart.ci"
WAIT=${TART_UPGRADE_WAIT:-300}    # seconds for the guest to go down, and again for it to be back with its runners

die() { echo "$1" >&2; exit "${2:-1}"; }
busy() { die "not now: $1. Nothing was changed." 75; }
version() { "$1/$BIN" --version; }
vm_pid() { launchctl print "$LAUNCHD" 2>/dev/null | awk '$1 == "pid" { pid = $3 } END { print pid }' || true; }
open_files() { lsof -nP -p "$(vm_pid)" "$@" 2>/dev/null || true; }
sockets() { open_files | grep -c unix || true; }
# Whether the VM's process runs the Tart in app $1: by the file's number, which a rename keeps.
vm_runs() {
  local file
  [ -d "$1" ] || return 1
  file=$(ls -i "$1/$BIN" | awk '{ print $1 }')
  open_files -a -d txt -Fin | grep -qx "i$file"
}
# $1 in the guest, through the Tart its VM runs on, ended after $2 seconds.
guest() {
  local app=$APP
  if vm_runs "$OLD"; then app=$OLD; fi
  perl -e 'alarm shift; exec @ARGV or exit 127' "${2:-30}" "$app/$BIN" exec ci /bin/zsh -c "$1" </dev/null
}
JOB='ps -axo command= | grep -q "[/]Runner\.Worker "'
EACH='for p in ~/Library/LaunchAgents/actions.runner.*.plist; do j=gui/$(id -u)/${p:t:r};'
ci_job() { guest "if $JOB; then echo job; else echo none; fi" 2>/dev/null || true; }    # job, none, or no answer
# The look and the unloading in one. One unloaded is left alone by the guest's ci-runner-keepalive.
runners_off() { guest "if $JOB; then echo job; exit; fi; $EACH launchctl bootout \$j 2>/dev/null; done; echo off" 90 2>/dev/null || true; }
runners_up() { [ "$(guest "$EACH launchctl print \$j 2>/dev/null | grep -q 'state = running' || { echo no; exit; }; done; echo up" 2>/dev/null)" = up ]; }
runners_on() {
  local i
  for i in 1 2 3 4 5 6 7 8 9 10; do    # one still going down cannot be loaded yet
    guest "$EACH launchctl bootstrap gui/\$(id -u) \$p 2>/dev/null; done; true" >/dev/null 2>&1 || true
    if runners_up; then return 0; fi
    sleep 3
  done
  return 1
}

new= at=start
finish() {
  local rc=$?
  trap - EXIT
  [ -z "$new" ] || rm -rf -- "$new"
  case "$at" in
    off | down)
      # Down, and the VM's process from before still there: it did not restart.
      if [ "$at" = down ] && { [ $rc -eq 0 ] || [ "$MODE" = --back-from-silent ] || [ -z "${before:-}" ] || ! kill -0 "$before" 2>/dev/null; }; then
        [ $rc -eq 0 ] || echo "THE CI VM MAY BE DOWN. Its log: ~/Library/Logs/com.ejcampbell.tart.ci.log. Run this again to finish, or go back: --back, or --back-from-silent when the VM does not answer." >&2
      elif runners_on; then echo "The VM was not restarted; its runners take jobs again." >&2
      else echo "THE CI VM'S RUNNERS ARE OFF and could not be put back. In the VM: launchctl bootstrap gui/\$(id -u) <each ~/Library/LaunchAgents/actions.runner.*.plist>" >&2; rc=1; fi ;;
  esac
  exit $rc
}
trap finish EXIT

[ "$HOME/.local/bin/tart" -ef "$APP/$BIN" ] || die "$HOME/.local/bin/tart, which launchd starts the VM with, is not $APP"
echo "tart $(version "$APP"), VM process $(vm_pid), $(sockets) sockets open in it"
if vm_runs "$APP"; then current=1; else current=; echo "the VM does not run on that Tart yet"; fi

swap=1
case "$MODE" in
  --upgrade)
    if [ "$(version "$APP")" = "$VERSION" ]; then
      if [ -n "$current" ] && runners_up; then echo "tart is $VERSION already, the VM runs on it and its runners run"; exit 0; fi
      swap=
    else
      new=$(mktemp -d "$APPS/tart-new.XXXXXX")
      curl -fsSL --connect-timeout 20 --max-time 600 -o "$new/tart.tar.gz" "https://github.com/cirruslabs/tart/releases/download/$VERSION/tart.tar.gz" || die "the download failed"
      echo "$SHA256  $new/tart.tar.gz" | shasum -a 256 -c - >/dev/null || die "the download is not the pinned one"
      tar -C "$new" -xzf "$new/tart.tar.gz" || die "the download does not unpack"
      codesign --verify --deep --strict "$new/tart.app" || die "the download's signature is broken"
      signed=$(codesign -dv "$new/tart.app" 2>&1) || die "the download is not signed"
      printf '%s\n' "$signed" | grep -x "TeamIdentifier=$TEAM" >/dev/null || die "the download is not signed by $TEAM"
      [ "$(version "$new/tart.app")" = "$VERSION" ] || die "the download is not version $VERSION"
    fi ;;
  --back*)
    if [ "$(version "$APP")" != "$VERSION" ]; then    # gone back already, wholly or halfway
      if [ -n "$current" ] && runners_up; then echo "tart is $(version "$APP") already, the VM runs on it and its runners run"; exit 0; fi
      swap=
    else
      [ -d "$OLD" ] || die "no $OLD to go back to"
    fi ;;
esac

before=$(vm_pid)
if [ "$MODE" != --back-from-silent ]; then
  builds=$("$HOME/.local/bin/mac-build" --status) || die "mac-build --status failed"
  printf '%s\n' "$builds" | sed 's/^/  /' | cut -c1-120
  slots=$(printf '%s\n' "$builds" | grep -E '^slot [0-9]+') || die "mac-build names no slot"
  if printf '%s\n' "$slots" | grep -v ': free$' >/dev/null; then busy "a build holds a slot"; fi
  case "$(ci_job)" in
    none) ;;
    job) busy "a CI job runs in the VM" ;;
    *) busy "the VM does not say whether a CI job runs" ;;
  esac
  if [ "$MODE" = --check ]; then
    runners_up || die "no build and no CI job, but a runner in the VM is not running"
    echo "quiet: no build, no CI job, and the VM's runners run"
    exit 0
  fi
  at=off
  case "$(runners_off)" in
    off) ;;
    job) at=start; busy "a CI job runs in the VM" ;;
    *) die "not now: the VM stopped answering. Tart was not changed." 75 ;;
  esac
fi

exchange() { # $1 becomes tart.app, and the one there now $OLD. Fails only with tart.app as it was.
  local aside
  aside=$(mktemp -d "$APPS/tart-aside.XXXXXX") || return 1
  if [ -d "$OLD" ]; then mv "$OLD" "$aside/older.app" || { rmdir "$aside"; return 1; }; fi
  if [ "$1" = "$OLD" ]; then set -- "$aside/older.app"; fi
  if ! { mv "$APP" "$OLD" && mv "$1" "$APP"; }; then
    [ -d "$APP" ] || mv "$OLD" "$APP"
    [ ! -d "$aside/older.app" ] || mv "$aside/older.app" "$OLD"
    rmdir "$aside"
    return 1
  fi
  rm -rf -- "$aside" || true
}
if [ -n "$swap" ]; then
  if [ -n "$new" ]; then exchange "$new/tart.app"; else exchange "$OLD"; fi || die "Tart could not be swapped"
fi
echo "tart is $(version "$APP") now; restarting the VM"

at=down
restart() { launchctl kickstart -k "$LAUNCHD" >/dev/null || die "launchd does not start the VM"; }
if [ "$MODE" = --back-from-silent ] || [ -z "$before" ]; then
  restart
else
  guest 'sudo -n /sbin/shutdown -h now' >/dev/null 2>&1 || true
  end=$((SECONDS + WAIT))
  while kill -0 "$before" 2>/dev/null; do
    if [ $SECONDS -ge $end ]; then echo "the guest did not go down in $WAIT s: ending it"; restart; break; fi
    sleep 1
  done
fi
end=$((SECONDS + WAIT))
until now=$(vm_pid) && [ -n "$now" ] && [ "$now" != "$before" ] && runners_up; do
  [ $SECONDS -lt $end ] || die "after $WAIT s the VM does not answer, or a runner in it does not run"
  sleep 3
done
vm_runs "$APP" || die "the VM runs, but not on $APP"
a=$(sockets); for i in 1 2 3 4 5 6 7 8 9 10; do guest true || die "the VM stopped answering"; done; b=$(sockets)
at=done
echo "the VM answers and its runners run. Sockets: $a, and $b after 10 calls"
[ "$MODE" != --upgrade ] || [ $((b - a)) -lt 5 ] || die "the calls still leave sockets open"
WORK
# A lost connection ends none of this: tee goes on writing the log.
trap '' HUP PIPE
set -o pipefail
LOG="$HOME/Library/Logs/mac-tart-upgrade.log"
date >> "$LOG"
lockf -k -t 0 "$LOG.lock" /bin/bash -c "$WORK" mac-tart-upgrade "$@" </dev/null 2>&1 | tee -a "$LOG"
exit
}
REMOTE
