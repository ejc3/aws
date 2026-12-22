#!/bin/bash
# scripts/mac/xcode-setup on a real Mac, as real root, under real launchd, with a real Xcode: what the stand-ins of
# test-xcode-setup.py cannot show. It installs a root daemon and removes Xcode's components, so it runs only on a
# disposable CI runner (.github/workflows/mac-xcode-setup.yml), whose sudo needs no password.
set -euo pipefail
[ "$(uname -s)" = Darwin ] && [ "${GITHUB_ACTIONS:-}" = true ] && [ "${RUNNER_ENVIRONMENT:-}" = github-hosted ] \
  || { echo "only for a disposable GitHub-hosted macOS runner" >&2; exit 2; }
root=$(cd "$(dirname "$0")/.." && pwd)
dir=/Library/com.ejc3.xcode-setup
app=$HOME/Applications/Xcode.app
prefs=/Library/Preferences/com.apple.dt.Xcode
frameworks=/Library/Developer/PrivateFrameworks
work=$(mktemp -d)
step() { printf '\n=== %s %s\n' "$(date +%T)" "$*"; }
die() { echo "FAILED: $*" >&2; cat "$dir/state" "$dir/log" >&2 || true; exit 1; }
# Wait for the daemon to say so. 15 minutes is a hang guard, not a timing assumption.
await() {
  local n=0
  until grep -Eq "$1" "$dir/state" 2>/dev/null; do n=$((n + 1)); [ $n -lt 900 ] || die "the state never matched: $1"; sleep 1; done
  cat "$dir/state"
}
# A hang guard: the command is ended, and the test with it, after so many seconds.
bounded() { /usr/bin/perl -e 'alarm shift; exec @ARGV or die "$!\n"' "$@"; }
ask() { "$app/Contents/Developer/usr/bin/xcodebuild" "$@"; }

# The documented local administrator steps, using only this disposable runner's passwordless sudo.
setup() {
  case "$1" in
    install)
      git -C "$root" show "$2:scripts/mac/xcode-setup" > "$work/xcode-setup"
      sudo -n /usr/bin/env -i /usr/bin/perl "$work/xcode-setup" install --user "$(id -un)" --commit "$2" ;;
    verify) /usr/bin/env -i /usr/bin/perl "$dir/xcode-setup" verify ;;
    uninstall) sudo -n /usr/bin/env -i /usr/bin/perl "$dir/xcode-setup" uninstall ;;
    *) return 2 ;;
  esac
}

step "The mini before an update: an older Xcode in ~/Applications, every file root's, and its components"
sw_vers
new=$(readlink -f /Applications/Xcode.app)
old=$(for x in /Applications/Xcode*.app; do readlink -f "$x"; done | sort -uV | head -1)
[ "$old" != "$new" ] || die "this runner has only one Xcode"
mkdir -p "$HOME/Applications"
cp -c -R "$old" "$app"
cp -c -R "$new" "$work/new.app"
sudo chown -h -R root:wheel "$app" "$work/new.app"
sudo mv "$frameworks" "$work/frameworks"
sudo installer -pkg "$app/Contents/Resources/Packages/XcodeSystemResources.pkg" -target /
version() { /usr/libexec/PlistBuddy -c 'Print :CFBundleVersion' "$frameworks/CoreDevice.framework/Versions/A/Resources/Info.plist"; }
before=$(version)
echo "$old, CoreDevice $before"
ask -license check
ask -checkFirstLaunchStatus

step "Install by the documented command, and verify"
commit=$(git -C "$root" rev-parse HEAD)
setup install "$commit"
setup verify | tee "$work/verify"
grep -q "ok    dry run as $(id -un): ready: .*nothing to do" "$work/verify"
grep -q "ok    builds and phones: idle" "$work/verify"
grep -q "ok    a made-up unsigned Xcode, its files root's: refused: it does not carry Apple's signature" "$work/verify"
grep -q "ok    a made-up unsigned Xcode, its files partly $(id -un)'s: refused: root does not own every file" "$work/verify"
grep -q "ok    Xcode .* as root, from the verified copy: ready" "$work/verify"
grep -q "xcode-setup: all checks passed" "$work/verify"
if grep -q FAIL "$work/verify"; then die "verify"; fi

step "The update: the newer Xcode takes its place, while a build runs. It waits, then installs the components from the copy"
mkfifo "$work/end"
"$root/scripts/mac/bin/mac-build" /bin/sh -c "echo > '$work/building'; exec /bin/cat '$work/end'" &
build=$!
trap 'kill $build 2>/dev/null || true' EXIT
until [ -e "$work/building" ]; do kill -0 $build || die "the build never started"; sleep 1; done
sudo mv "$app" "$work/old.app"
sudo mv "$work/new.app" "$app"
echo "$(date -u +%T) replaced; the daemon finds out by itself"
rc=0; ask -checkFirstLaunchStatus || rc=$?
[ $rc = 69 ] || die "-checkFirstLaunchStatus exits $rc: the newer Xcode does not ask for its components"
await '^detail=to install Xcode.s components: a build is running$'
"$root/scripts/mac/bin/mac-device" --status 2> "$work/err" | tee "$work/status"
grep -q "com.ejc3.xcode-setup installs them by itself; it last said: waiting" "$work/status"
[ ! -s "$work/err" ] || { cat "$work/err"; die "mac-device printed warnings"; }
kill -0 $build || die "the build ended early"
bounded 60 /bin/sh -c "echo done > '$work/end'"
wait $build
trap - EXIT
await "^detail=installed Xcode .*'s components$"
ask -checkFirstLaunchStatus
echo "CoreDevice $before is now $(version)"
[ "$(version)" != "$before" ] || die "CoreDevice was not updated"
# The command that waited for an administrator for a week, as the login user.
bounded 300 "$app/Contents/Developer/usr/bin/devicectl" list devices < /dev/null | tee "$work/devices"
grep -q "No devices found\|Identifier" "$work/devices"

step "A licence to accept: it stops, and installs nothing"
sudo defaults export "$prefs" "$work/prefs.plist"
sudo defaults delete "$prefs"
rc=0; ask -license check || rc=$?
[ $rc = 69 ] || die "-license check exits $rc without an accepted licence"
sudo mv "$frameworks/CoreDevice.framework" "$work/"
sudo touch "$app/Contents/version.plist"
await '^state=licence$'
if [ -e "$frameworks/CoreDevice.framework" ]; then die "it installed without a licence"; fi
rc=0; ask -license check || rc=$?
[ $rc = 69 ] || die "-license check now exits $rc: the licence must still be waiting"
sudo defaults import "$prefs" "$work/prefs.plist"
ask -license check
sudo launchctl kickstart system/com.ejc3.xcode-setup
await '^state=ready$'
version

step "A bundle the login user swapped in: asked with that user's rights, never run as root"
sudo mv "$app" "$work/real.app"
mkdir -p "$app/Contents/Developer/usr/bin"
for group in wheel admin; do
  echo secret > "$work/$group"
  sudo chown "root:$group" "$work/$group"
  sudo chmod 040 "$work/$group"
done
cat > "$app/Contents/Developer/usr/bin/xcodebuild" <<SWAPPED
#!/bin/sh
{ echo "uid=\$(id -u) ruid=\$(id -ru) gid=\$(id -g)"
  /bin/cat '$work/wheel' 2>/dev/null && echo "READ wheel's file"
  /bin/cat '$work/admin' 2>/dev/null && echo "READ admin's file"
  /bin/ls /private/var/root >/dev/null 2>&1 && echo "READ root's home"
  for n in 3 4 5 6 7 8 9; do ( : <&\$n ) 2>/dev/null && echo "INHERITED descriptor \$n"; done
  /usr/bin/touch '$dir/planted' 2>/dev/null && echo "WROTE the daemon's folder"
} >> /tmp/swapped-ran
[ "\$1" = -license ] && exit 0
exit 69
SWAPPED
chmod 755 "$app/Contents/Developer/usr/bin/xcodebuild"
cp "$work/real.app/Contents/version.plist" "$work/real.app/Contents/Info.plist" "$app/Contents/"
sudo launchctl kickstart system/com.ejc3.xcode-setup
await '^state=refused$'
sort -u /tmp/swapped-ran
[ "$(sort -u /tmp/swapped-ran)" = "uid=$(id -u) ruid=$(id -u) gid=$(id -g)" ] || die "the swapped bundle had more than the login user's rights"
rm -rf "$app"
sudo mv "$work/real.app" "$app"

step "Install again over itself, verify, uninstall"
setup install "$commit"
setup verify
setup uninstall
for left in "$dir" /Library/LaunchDaemons/com.ejc3.xcode-setup.plist; do [ ! -e "$left" ] || die "$left is left"; done
if launchctl print system/com.ejc3.xcode-setup >/dev/null 2>&1; then die "the daemon is still loaded"; fi
printf '\nall passed\n'
