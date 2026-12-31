#!/usr/bin/env bash
#
# macrun-setup -- provision, verify, stage-register and promote a rented MacRun bare-metal CI runner
# for dolphin-labs-hq (#1466, #1468).
#
#   scripts/macrun-setup.sh <unit> <ssh-dest>                          provision + install fseventsd-guard + disable Spotlight + verify (does not register)
#   scripts/macrun-setup.sh <unit> <ssh-dest> --provision              install required brew packages, Rust and iOS runtime
#   scripts/macrun-setup.sh <unit> <ssh-dest> --install-fseventsd-guard install root LaunchDaemon that restarts fseventsd if it leaks >= 512 MiB (#1725)
#   scripts/macrun-setup.sh <unit> <ssh-dest> --disable-spotlight      disable Spotlight indexing on /System/Volumes/Data and mark ~/actions-runner/_work (#1788)
#   scripts/macrun-setup.sh <unit> <ssh-dest> --hw-check               read-only hardware health check (abrupt reboots, PMU vddmain_uvlo, panics, thermals; #1768)
#   scripts/macrun-setup.sh <unit> <ssh-dest> --verify                 check toolchain, runner PATH, iOS 26.5 sim boot, audio, disk, no signing keys, fseventsd-guard, Spotlight, hw-check
#   scripts/macrun-setup.sh <unit> <ssh-dest> --register               verify, then register with ONLY <unit> label (staged; takes no pool jobs yet)
#   scripts/macrun-setup.sh <unit> <ssh-dest> --promote                verify, then add pool labels (ios-pool, ios-queue, ios-simulator, ios-fast, ios-audio, bare-metal)
#
# Safety properties:
#   - Every installer receives </dev/null so Homebrew/xcodebuild never swallow a piped remote script.
#   - Verification runs under `env -i` with ~/actions-runner/.path and .env, matching the LaunchAgent
#     service environment rather than an interactive login shell.
#   - Verification boots and deletes a real iOS 26.5 simulator, tests CoreAudio playback, checks free
#     disk >= 50 GiB, and refuses if any code-signing identity is installed (signing stays on the mini).
#   - `--register` attaches only `<unit>` so the runner cannot drain real CI queues before a targeted
#     smoke job passes; `--promote` refuses unless `--verify` passes first.
set -euo pipefail

CI_ORG=dolphin-labs-hq
# Keep Rust pins in step with scripts/mac-vm-setup.sh (scripts/test-macrun-setup.py enforces equality).
RUST_CHANNEL=1.99.1
RUSTUP_VERSION=1.29.3
RUSTUP_SHA256=63752a1919a3a4793173ec70f8f212621a7ce38ba6a246095984482f4de20f9f
RUST_TARGETS=aarch64-apple-ios,aarch64-apple-ios-sim,x86_64-apple-ios,aarch64-apple-darwin,x86_64-apple-darwin,wasm32-unknown-unknown

# The Xcode dolphin-labs' workflows pin (XCODE: /Applications/Xcode_27.2.app) and macrun-unit-06 has. Its jobs build with
# whichever Xcode is selected, so a Mac on another one can pass a change that the rest fail.
REQUIRED_XCODE_VERSION=27.2
REQUIRED_XCODE_BUILD=27B52
REQUIRED_IOS_VERSION=26.5
REQUIRED_IOS_BUILD=23F77
MIN_FREE_GIB=50
BREW_PACKAGES=(awscli cocoapods fastlane ffmpeg gh git jq node@22 pnpm python@3.12 scons sdl2-compat sdl3 xcodegen)
POOL_LABELS=(ios-pool ios-queue ios-simulator ios-fast ios-audio bare-metal)

SCRIPT_DIR=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
GUARD_SCRIPT="${SCRIPT_DIR}/macrun-fseventsd-guard.sh"
HW_CHECK_SCRIPT="${SCRIPT_DIR}/macrun-hw-check.sh"

usage() {
  echo "usage: macrun-setup.sh macrun-unit-NN USER@HOST [--provision|--install-fseventsd-guard|--disable-spotlight|--hw-check|--verify|--register|--promote]" >&2
  exit 2
}

UNIT=${1:-}
DEST=${2:-}
MODE=${3:---default}
[ $# -ge 2 ] && [ $# -le 3 ] || usage
[[ $UNIT =~ ^macrun-unit-[0-9]{2,}$ ]] || { echo "invalid unit name: $UNIT (expected macrun-unit-NN)" >&2; exit 2; }
[[ $DEST =~ ^[A-Za-z0-9][A-Za-z0-9._-]*@[A-Za-z0-9][A-Za-z0-9.:_-]*$ ]] || { echo "invalid ssh dest: $DEST" >&2; exit 2; }

case "$MODE" in
  --default|--provision|--install-fseventsd-guard|--disable-spotlight|--hw-check|--verify|--register|--promote) ;;
  *) usage ;;
esac

SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=15)
SUDO_PASS=""
SUDO_PASS_READ=0
trap 'unset SUDO_PASS' EXIT

run_remote_root_script() {
  local script="$1"
  if [ "${MACRUN_SUDO_STDIN:-0}" = "1" ]; then
    if [ "$SUDO_PASS_READ" -eq 0 ]; then
      IFS= read -r SUDO_PASS || [ -n "$SUDO_PASS" ]
      [ -n "$SUDO_PASS" ] || { echo "MACRUN_SUDO_STDIN=1 requires a non-empty sudo password line on stdin" >&2; exit 1; }
      SUDO_PASS_READ=1
    fi
    # sudo -k forces -S to consume the password line from stdin; exec </dev/null closes stdin inside root's shell;
    # a trailing sudo -k clears any cached timestamp. printf is a bash builtin, so SUDO_PASS stays off argv.
    printf '%s\n' "$SUDO_PASS" | ssh -T "${SSH_OPTS[@]}" "$DEST" "sudo -k -S -p '' /bin/bash -c $(printf '%q' "$script"); rc=\$?; sudo -k 2>/dev/null || true; exit \$rc"
  elif ssh "${SSH_OPTS[@]}" "$DEST" 'sudo -n true' </dev/null >/dev/null 2>&1; then
    ssh "${SSH_OPTS[@]}" "$DEST" "sudo -n /bin/bash -c $(printf '%q' "$script")" </dev/null
  else
    ssh -tt "${SSH_OPTS[@]}" "$DEST" "sudo -k /bin/bash -c $(printf '%q' "$script"); rc=\$?; sudo -k 2>/dev/null || true; exit \$rc"
  fi
}

remote_provision() {
  ssh "${SSH_OPTS[@]}" "$DEST" bash -seuo pipefail <<REMOTE
export PATH="/opt/homebrew/opt/python@3.12/bin:/opt/homebrew/opt/node@22/bin:/opt/homebrew/bin:\$HOME/.cargo/bin:\$PATH"

echo "[macrun-setup] installing Homebrew packages..."
/opt/homebrew/bin/brew install --quiet ${BREW_PACKAGES[*]} </dev/null
ln -sf /opt/homebrew/opt/python@3.12/bin/python3.12 /opt/homebrew/bin/python3.12

echo "[macrun-setup] ensuring pinned rustup ${RUSTUP_VERSION} + Rust ${RUST_CHANNEL}..."
if [ ! -x "\$HOME/.cargo/bin/rustup" ]; then
  curl -fsSL "https://static.rust-lang.org/rustup/archive/${RUSTUP_VERSION}/aarch64-apple-darwin/rustup-init" -o /tmp/rustup-init
  printf '%s  /tmp/rustup-init\n' "${RUSTUP_SHA256}" | shasum -a 256 -c -
  chmod +x /tmp/rustup-init
  /tmp/rustup-init -y --no-modify-path --default-toolchain "${RUST_CHANNEL}" --profile minimal </dev/null
  rm -f /tmp/rustup-init
else
  "\$HOME/.cargo/bin/rustup" toolchain install "${RUST_CHANNEL}" --profile minimal </dev/null
  "\$HOME/.cargo/bin/rustup" default "${RUST_CHANNEL}" </dev/null
fi
IFS=, read -r -a targets <<< "${RUST_TARGETS}"
"\$HOME/.cargo/bin/rustup" target add "\${targets[@]}" </dev/null

echo "[macrun-setup] ensuring iOS ${REQUIRED_IOS_VERSION} (${REQUIRED_IOS_BUILD}) simulator runtime..."
if ! xcrun simctl list runtimes | grep -q "iOS ${REQUIRED_IOS_VERSION}"; then
  xcodebuild -downloadPlatform iOS -buildVersion "${REQUIRED_IOS_BUILD}" </dev/null
fi

echo "[macrun-setup] writing ~/actions-runner/.env and .path..."
[ -d "\$HOME/actions-runner" ] && [ ! -L "\$HOME/actions-runner" ] || { echo "missing or symlinked \$HOME/actions-runner" >&2; exit 1; }
printf 'LANG=C.UTF-8\n' > "\$HOME/actions-runner/.env"
printf '/opt/homebrew/opt/python@3.12/bin:/opt/homebrew/opt/node@22/bin:/opt/homebrew/bin:%s/.cargo/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:/Library/Apple/usr/bin\n' "\$HOME" > "\$HOME/actions-runner/.path"
[ ! -L "\$HOME/actions-runner/_work" ] || { echo "refusing symlink at \$HOME/actions-runner/_work" >&2; exit 1; }
mkdir -p "\$HOME/actions-runner/_work"
[ ! -L "\$HOME/actions-runner/_work/.metadata_never_index" ] || { echo "refusing symlink at \$HOME/actions-runner/_work/.metadata_never_index" >&2; exit 1; }
[ ! -e "\$HOME/actions-runner/_work/.metadata_never_index" ] || [ -f "\$HOME/actions-runner/_work/.metadata_never_index" ] || { echo "refusing non-regular file at \$HOME/actions-runner/_work/.metadata_never_index" >&2; exit 1; }
: > "\$HOME/actions-runner/_work/.metadata_never_index"
echo "[macrun-setup] provision complete"
REMOTE
}

remote_install_fseventsd_guard() {
  [ -f "$GUARD_SCRIPT" ] || { echo "missing $GUARD_SCRIPT" >&2; exit 1; }
  local guard_b64 plist_b64 root_installer
  guard_b64=$(base64 < "$GUARD_SCRIPT" | tr -d '\r\n')
  plist_b64=$(base64 <<'PLIST' | tr -d '\r\n'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.dolphinlabs.fseventsd-guard</string>
    <key>ProgramArguments</key>
    <array>
        <string>/usr/local/libexec/fseventsd-guard.sh</string>
    </array>
    <key>RunAtLoad</key>
    <true/>
    <key>StartInterval</key>
    <integer>1800</integer>
    <key>ProcessType</key>
    <string>Standard</string>
    <key>StandardErrorPath</key>
    <string>/var/log/fseventsd-guard.log</string>
    <key>StandardOutPath</key>
    <string>/var/log/fseventsd-guard.log</string>
</dict>
</plist>
PLIST
)

  # Pass the non-secret installer payload directly to root's shell without writing any
  # runner-writable temp script (eliminates local-to-root TOCTOU from concurrent CI jobs).
  # Uses read -d '' instead of $(cat ...) so macOS Bash 3.2 does not misparse nested parens.
  IFS= read -r -d '' root_installer <<INSTALLER || true
exec </dev/null
set -euo pipefail
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
umask 022

check_root_dir() {
  local dir="\$1" uid mode
  [ ! -L "\$dir" ] || { echo "refusing symlink at \$dir" >&2; exit 1; }
  [ -d "\$dir" ] || install -d -m 0755 -o root -g wheel "\$dir"
  uid=\$(stat -f '%u' "\$dir")
  mode=\$(stat -f '%Lp' "\$dir")
  [ "\$uid" = "0" ] || { echo "refusing non-root directory \$dir (uid=\$uid)" >&2; exit 1; }
  [[ \$mode =~ ^[0-7]{3,4}\$ ]] || { echo "unexpected mode \$mode on \$dir" >&2; exit 1; }
  [ \$(( (8#\$mode) & 022 )) -eq 0 ] || { echo "refusing group/world-writable directory \$dir (mode=\$mode)" >&2; exit 1; }
}

check_root_dir /usr/local
check_root_dir /usr/local/libexec
check_root_dir /Library/LaunchDaemons

stage=\$(mktemp -d /var/tmp/fseventsd-guard.XXXXXX)
trap 'rm -rf -- "\$stage"' EXIT
chmod 0700 "\$stage"

printf '%s' '${guard_b64}' | /usr/bin/base64 -D > "\$stage/fseventsd-guard.sh"
chown root:wheel "\$stage/fseventsd-guard.sh"
chmod 0755 "\$stage/fseventsd-guard.sh"

printf '%s' '${plist_b64}' | /usr/bin/base64 -D > "\$stage/com.dolphinlabs.fseventsd-guard.plist"
chown root:wheel "\$stage/com.dolphinlabs.fseventsd-guard.plist"
chmod 0644 "\$stage/com.dolphinlabs.fseventsd-guard.plist"
/usr/bin/plutil -lint "\$stage/com.dolphinlabs.fseventsd-guard.plist"

mv -f "\$stage/fseventsd-guard.sh" /usr/local/libexec/fseventsd-guard.sh
mv -f "\$stage/com.dolphinlabs.fseventsd-guard.plist" /Library/LaunchDaemons/com.dolphinlabs.fseventsd-guard.plist

/bin/launchctl bootout system/com.dolphinlabs.fseventsd-guard >/dev/null 2>&1 || true
tries=0
while /bin/launchctl print system/com.dolphinlabs.fseventsd-guard >/dev/null 2>&1; do
  tries=\$((tries + 1))
  [ "\$tries" -le 60 ] || { echo "com.dolphinlabs.fseventsd-guard did not unload within 30 seconds" >&2; exit 1; }
  sleep 0.5
done

# Run once synchronously before bootstrap so RunAtLoad does not race with a manual invocation.
/usr/local/libexec/fseventsd-guard.sh
/bin/launchctl bootstrap system /Library/LaunchDaemons/com.dolphinlabs.fseventsd-guard.plist
/bin/launchctl print system/com.dolphinlabs.fseventsd-guard | grep -E "state =|last exit code|run interval|program ="
INSTALLER

  run_remote_root_script "$root_installer"
  echo "[macrun-setup] installed com.dolphinlabs.fseventsd-guard on ${UNIT}"
}

remote_disable_spotlight() {
  # Mark the runner work tree as non-indexed as the runner user (never write inside $HOME as root).
  ssh "${SSH_OPTS[@]}" "$DEST" bash -seuo pipefail <<'REMOTE'
[ -d "$HOME/actions-runner" ] && [ ! -L "$HOME/actions-runner" ] || { echo "missing or symlinked $HOME/actions-runner" >&2; exit 1; }
[ ! -L "$HOME/actions-runner/_work" ] || { echo "refusing symlink at $HOME/actions-runner/_work" >&2; exit 1; }
mkdir -p "$HOME/actions-runner/_work"
[ ! -L "$HOME/actions-runner/_work/.metadata_never_index" ] || { echo "refusing symlink at $HOME/actions-runner/_work/.metadata_never_index" >&2; exit 1; }
[ ! -e "$HOME/actions-runner/_work/.metadata_never_index" ] || [ -f "$HOME/actions-runner/_work/.metadata_never_index" ] || { echo "refusing non-regular file at $HOME/actions-runner/_work/.metadata_never_index" >&2; exit 1; }
: > "$HOME/actions-runner/_work/.metadata_never_index"
REMOTE

  local root_spotlight
  IFS= read -r -d '' root_spotlight <<'SPOTLIGHT' || true
exec </dev/null
set -euo pipefail
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
umask 022

/usr/bin/mdutil -i off /System/Volumes/Data
/usr/bin/mdutil -d /System/Volumes/Data
/usr/bin/mdutil -i off / >/dev/null 2>&1 || true

status=$(/usr/bin/mdutil -s /System/Volumes/Data)
printf '%s\n' "$status"
/usr/bin/grep -qiE 'Indexing( and searching)? disabled' <<<"$status" || {
  echo "Spotlight indexing is still enabled on /System/Volumes/Data" >&2
  exit 1
}
SPOTLIGHT

  run_remote_root_script "$root_spotlight"
  echo "[macrun-setup] disabled Spotlight indexing on ${UNIT}"
}

remote_hw_check() {
  [ -f "$HW_CHECK_SCRIPT" ] || { echo "missing $HW_CHECK_SCRIPT" >&2; exit 1; }
  ssh "${SSH_OPTS[@]}" "$DEST" bash -seuo pipefail < "$HW_CHECK_SCRIPT"
}

remote_verify() {
  [ -f "$HW_CHECK_SCRIPT" ] || { echo "missing $HW_CHECK_SCRIPT" >&2; exit 1; }
  local hw_b64
  hw_b64=$(base64 < "$HW_CHECK_SCRIPT" | tr -d '\r\n')
  ssh "${SSH_OPTS[@]}" "$DEST" bash -seuo pipefail <<REMOTE
[ -f "\$HOME/actions-runner/.path" ] || { echo "FAIL: missing ~/actions-runner/.path" >&2; exit 1; }
[ -f "\$HOME/actions-runner/.env" ] || { echo "FAIL: missing ~/actions-runner/.env" >&2; exit 1; }
RUNNER_PATH=\$(tr -d '\r\n' < "\$HOME/actions-runner/.path")

env -i HOME="\$HOME" PATH="\$RUNNER_PATH" LANG=C.UTF-8 bash -seuo pipefail <<'CHECK'
fail() { echo "FAIL: \$*" >&2; exit 1; }

echo "[verify] 1. toolchain under runner service PATH"
python3.12 --version || fail "python3.12 missing from runner PATH"
node -v | grep -q '^v22\.' || fail "node@22 missing from runner PATH"
pnpm --version || fail "pnpm missing"
scons --version >/dev/null || fail "scons missing"
aws --version || fail "awscli missing"
ffmpeg -version | head -n 1 || fail "ffmpeg missing"
xcodegen --version || fail "xcodegen missing"
pod --version || fail "cocoapods missing"
gh --version | head -n 1 || fail "gh missing"
jq --version || fail "jq missing"
rustc --version | grep -q " ${RUST_CHANNEL} " || fail "rustc ${RUST_CHANNEL} not active"
cargo --version || fail "cargo missing"

installed_targets=\$(rustup target list --installed)
IFS=, read -r -a required_targets <<< "${RUST_TARGETS}"
for t in "\${required_targets[@]}"; do
  grep -qx "\$t" <<<"\$installed_targets" || fail "missing rust target \$t"
done

echo "[verify] 2. Xcode & iOS ${REQUIRED_IOS_VERSION} simulator smoke boot"
xcode=\$(xcodebuild -version | paste -sd' ' -) || fail "xcodebuild failed"
[ "\$xcode" = "Xcode ${REQUIRED_XCODE_VERSION} Build version ${REQUIRED_XCODE_BUILD}" ] \\
  || fail "the selected Xcode is '\$xcode', and the pool's jobs need ${REQUIRED_XCODE_VERSION} (${REQUIRED_XCODE_BUILD}): install it and xcode-select it"
echo "\$xcode"
read -r runtime_id devtype < <(xcrun simctl list runtimes -j | python3.12 -c '
import json, sys
for r in json.load(sys.stdin).get("runtimes", []):
    if r.get("isAvailable") and r.get("version") == "${REQUIRED_IOS_VERSION}" and "iOS" in r.get("name", ""):
        dev = next((d["identifier"] for d in r.get("supportedDeviceTypes", []) if "iPhone" in d.get("name", "")), "")
        print(r["identifier"], dev)
        break
')
[ -n "\$runtime_id" ] || fail "iOS ${REQUIRED_IOS_VERSION} simulator runtime not installed"
[ -n "\$devtype" ] || fail "no compatible iPhone simulator device type for iOS ${REQUIRED_IOS_VERSION}"
sim_udid=\$(xcrun simctl create "macrun-setup-smoke" "\$devtype" "\$runtime_id") || fail "simulator create failed"
[ -n "\$sim_udid" ] || fail "simulator create returned empty udid"
cleanup_sim() {
  xcrun simctl shutdown "\$sim_udid" >/dev/null 2>&1 || true
  xcrun simctl delete "\$sim_udid" >/dev/null 2>&1 || true
}
trap cleanup_sim EXIT
xcrun simctl boot "\$sim_udid" || fail "simulator boot failed"
xcrun simctl bootstatus "\$sim_udid" -b >/dev/null || fail "simulator bootstatus failed"
cleanup_sim
trap - EXIT

echo "[verify] 3. CoreAudio playback"
tmp_aiff=\$(mktemp /tmp/macrun-audio.XXXXXX.aiff)
say -o "\$tmp_aiff" "ok" && afplay "\$tmp_aiff" || { rm -f "\$tmp_aiff"; fail "CoreAudio playback failed"; }
rm -f "\$tmp_aiff"

echo "[verify] 4. Free disk >= ${MIN_FREE_GIB} GiB"
free_gib=\$(df -g / | awk 'NR==2 {print \$4}')
[ "\$free_gib" -ge "${MIN_FREE_GIB}" ] || fail "only \${free_gib} GiB free on / (need >= ${MIN_FREE_GIB} GiB)"

echo "[verify] 5. No code-signing identities installed"
if ! security find-identity -v -p codesigning | grep -q "0 valid identities found"; then
  fail "code-signing identity found on MacRun host (signing stays on the mini)"
fi

echo "[verify] 6. fseventsd memory guard installed and loaded (#1725)"
[ -x /usr/local/libexec/fseventsd-guard.sh ] || fail "missing /usr/local/libexec/fseventsd-guard.sh (run --install-fseventsd-guard)"
[ -f /Library/LaunchDaemons/com.dolphinlabs.fseventsd-guard.plist ] || fail "missing /Library/LaunchDaemons/com.dolphinlabs.fseventsd-guard.plist (run --install-fseventsd-guard)"
/usr/bin/plutil -lint /Library/LaunchDaemons/com.dolphinlabs.fseventsd-guard.plist >/dev/null || fail "invalid com.dolphinlabs.fseventsd-guard.plist"
/bin/launchctl print system/com.dolphinlabs.fseventsd-guard >/dev/null 2>&1 || fail "com.dolphinlabs.fseventsd-guard is not loaded (run --install-fseventsd-guard)"

echo "[verify] 7. Spotlight indexing disabled on /System/Volumes/Data (#1788)"
spotlight_status=\$(/usr/bin/mdutil -s /System/Volumes/Data) || fail "mdutil -s /System/Volumes/Data failed"
/usr/bin/grep -qiE 'Indexing( and searching)? disabled' <<<"\$spotlight_status" || fail "Spotlight indexing is enabled on /System/Volumes/Data (run --disable-spotlight): \$spotlight_status"
[ -d "\$HOME/actions-runner" ] && [ ! -L "\$HOME/actions-runner" ] && [ ! -L "\$HOME/actions-runner/_work" ] && [ ! -L "\$HOME/actions-runner/_work/.metadata_never_index" ] && [ -f "\$HOME/actions-runner/_work/.metadata_never_index" ] || fail "missing ~/actions-runner/_work/.metadata_never_index (run --disable-spotlight)"
CHECK

echo "[verify] 8. Hardware health check (abrupt reboots, PMU faults, panics, thermals; #1768)"
printf '%s' '${hw_b64}' | /usr/bin/base64 -D | env -i HOME="\$HOME" PATH="\$RUNNER_PATH" LANG=C.UTF-8 bash -seuo pipefail || { echo "FAIL: hardware health check failed" >&2; exit 1; }

echo "VERIFY_OK: ${UNIT} ready (iOS ${REQUIRED_IOS_VERSION} sim booted, CoreAudio ok, 0 signing keys, fseventsd-guard installed, spotlight disabled, hw-check ok)"
REMOTE
}

remote_register() {
  remote_verify
  token=${RUNNER_REG_TOKEN:-}
  if [ -z "$token" ]; then
    token=$(gh api -X POST "orgs/${CI_ORG}/actions/runners/registration-token" --jq .token)
  fi
  [ -n "$token" ] || { echo "failed to obtain registration token" >&2; exit 1; }
  printf '%s\n' "$token" | ssh "${SSH_OPTS[@]}" "$DEST" "
    set -euo pipefail
    IFS= read -r TOKEN
    cd \"\$HOME/actions-runner\"
    ./config.sh \
      --url https://github.com/${CI_ORG} \
      --token \"\$TOKEN\" \
      --name ${UNIT} \
      --labels ${UNIT} \
      --work _work \
      --unattended \
      --replace </dev/null
    unset TOKEN
    ./svc.sh install </dev/null
    ./svc.sh start </dev/null
    ./svc.sh status
  "
  echo "[macrun-setup] ${UNIT} registered in STAGED mode (label: ${UNIT} only)."
  echo "[macrun-setup] Run targeted smoke jobs on runs-on: [self-hosted, macOS, ${UNIT}], then run:"
  echo "  scripts/macrun-setup.sh ${UNIT} ${DEST} --promote"
}

remote_promote() {
  remote_verify
  row=$(gh api --paginate "orgs/${CI_ORG}/actions/runners?per_page=100" \
    --jq ".runners[] | select(.name == \"${UNIT}\") | [.id, .status] | @tsv")
  count=$(printf '%s\n' "$row" | sed '/^$/d' | wc -l | tr -d ' ')
  [ "$count" = 1 ] || { echo "${UNIT} is registered ${count} times in ${CI_ORG}, expected 1" >&2; exit 1; }
  id=$(awk -F'\t' '{print $1}' <<<"$row")
  status=$(awk -F'\t' '{print $2}' <<<"$row")
  [ "$status" = "online" ] || { echo "${UNIT} is ${status}, not online; refusing to promote" >&2; exit 1; }
  args=()
  for label in "${POOL_LABELS[@]}"; do
    args+=(-f "labels[]=${label}")
  done
  gh api -X POST "orgs/${CI_ORG}/actions/runners/${id}/labels" "${args[@]}" --silent
  echo "[macrun-setup] promoted ${UNIT} (id=${id}) with labels: ${POOL_LABELS[*]}"
  echo "[macrun-setup] Next: add ${UNIT} to runner-app.tf, scripts/simulator-listeners.sh, and scripts/bare-metal-runners.sh."
}

case "$MODE" in
  --default)
    remote_provision
    remote_install_fseventsd_guard
    remote_disable_spotlight
    remote_verify
    ;;
  --provision)
    remote_provision
    ;;
  --install-fseventsd-guard)
    remote_install_fseventsd_guard
    ;;
  --disable-spotlight)
    remote_disable_spotlight
    ;;
  --hw-check)
    remote_hw_check
    ;;
  --verify)
    remote_verify
    ;;
  --register)
    remote_register
    ;;
  --promote)
    remote_promote
    ;;
esac
