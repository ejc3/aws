#!/usr/bin/env bash
#
# mac-vm-setup -- create one of the Mac mini's Tart macOS VMs (mac-vms.tf) and keep it running, from a Mac on the mini's
# LAN. Then put it on its Cloudflare route with scripts/mac-ssh-connector-setup.sh <vm>-mac --lan <mini>.
#
#   scripts/mac-vm-setup.sh ci    --lan mini-lan
#   scripts/mac-vm-setup.sh skevh --lan mini-lan
#   scripts/mac-vm-setup.sh ci    --lan mini-lan --runners    then: Xcode and the build tools in ci, and its runners
#
# --runners (ci or air-ci) provisions the VM the way dolphin-labs' apps/native/scripts/ci-vm.sh `provision` does (Xcode
# copied in from the host's ~/Applications/Xcode.app, Homebrew tools), then registers its runners. ci's are a pool
# named mini-<n> in dolphin-labs-hq's Default group: an eligible private repository can select any runner in the shared
# iOS pool or require the mini using its host label. air-ci's one runner is the signing runner (dolphin-labs #1891),
# and only its VM gets the builds' signing keychain. No VM is the signing runner's today: air-ci is a pool VM again
# (owner, 2026-12-14), and signing stays in the mini's ci VM until a VM is cloned fresh for it.
# Once the signing runner has taken the uploads, delete the keychain the pool's VM still holds:
#   scripts/mac-vm-setup.sh ci --lan mini-lan --drop-keychain
# To install only the test slots and the hourly disk cleaner (ci-disk-clean) on a running CI VM:
#   scripts/mac-vm-setup.sh ci --lan mini-lan --simulator-slots
# The MacBook's pool VM kidsports-ci (runner macbook-kidsports-1) takes that install and nothing else: kid-sports-highlights'
# scripts/ci-vm.sh makes the VM and registers its runner, under TART_HOME=/Volumes/Scratch/.tart-kidsports on the MacBook:
#   scripts/mac-vm-setup.sh kidsports-ci --lan mac --simulator-slots
# To install only Rust (dolphin-labs' pinned channel with the Apple targets, for jobs that build a crate as an Apple
# static library), which is safe while the runners build (it adds to the guest's ~/.cargo and nothing else):
#   scripts/mac-vm-setup.sh ci --lan mini-lan --rust
# Registration tokens are minted with this Mac's gh login (it needs the admin:org scope: gh auth refresh -s admin:org)
# and reach the VM on stdin only. Existing services keep running while GitHub reconciles the simulator label.
#
# On the mini (ssh <mini>), as its login user, with Tart at ~/.local/bin/tart (README "The Mac mini"):
#   * clones the VM from the base image pinned below, by digest, and sizes it (ci 9 cores / 28 GB / 200 GB disk, skevh
#     4 / 16 / 100: a Mac runs at most two macOS VMs at once, and these two leave the host 2 cores and 12 GB). An
#     existing VM is kept as it is: this never deletes or re-clones one.
#   * the LaunchAgent com.ejcampbell.tart.<vm>: `tart run --no-graphics <vm>` at login, restarted by launchd. ci also
#     gets the host's ~/Applications/Xcode.app read-only at /Volumes/My Shared Files/xcode.
#   * waits for the guest agent, grows the guest's disk, replaces the image's shared SSH host keys with the guest's
#     own (once), and for skevh authorizes Steve's own keys (nextjs_user_keys.skevh in nextjs-user-data.tf) for the
#     guest's admin, in a managed block.
#   * prints the guest's SSH host key, which mac-ssh-client.tf pins for `ssh <vm>-mac`.
# Re-running is safe: nothing that is already right is changed, and the VM is restarted only when its LaunchAgent changed.
set -euo pipefail

BASE=ghcr.io/cirruslabs/macos-tahoe-base@sha256:1b093499716409d29e8b5336844528e1cae375db97d2ad8e5aeff78cf0da201e
ROOT=$(cd "$(dirname "$0")/.." && pwd)

# GitHub adds self-hosted, macOS and ARM64. ios-pool is shared with the rented macrun-unit-06 (macbook-kidsports-1 was
# retired from heavyweight ios-pool jobs in #1374 and keeps ios-simulator only).
# mini selects this host and gww-ios supports workflows that still use the older label.
CI_ORG=dolphin-labs-hq
# ios-queue is on every mini: dolphin-labs' merge queue batches ask for it (docs/MERGE_QUEUE.md, "Runners: batches
# first"), so a batch runs on any free mini.
# tart-vm: every runner this script registers runs in a Tart VM (a 1024x768 display, the macos-tahoe-base image), so
# a job can ask for a VM (`ios-pool` and `tart-vm`) rather than whichever Mac in the pool is free: dolphin-labs #3618's
# tests fail only on these VMs, and a diagnostic run has to land on one.
VM_LABEL=tart-vm
# ios-fast (#1290): a Mac fast enough for one part of a merge-queue batch's iPhone UI suite (the mini's VM about 29
# minutes a part, the rented macrun-unit-06 16 to 18, the Air's VM 41 to 61). Every runner in the mini's VM carries it;
# macrun-unit-06 carries it by hand; the Air's never. dolphin-labs asks for it on a batch's UI parts only.
FAST_LABEL=ios-fast
# ios-audio (#1288): the simulator plays sound, which the audio-playing UI tests need. The simulator runner (mini-4)
# carries it, as does macrun-unit-06 by hand; never the Air's VM until its sound test ends (#1289).
AUDIO_LABEL=ios-audio
CI_LABELS=gww-ios,mini,ios-pool,ios-queue,$VM_LABEL,$FAST_LABEL
# The pool's labels, kept apart from CI_LABELS: a VM that registers with fewer (air-ci) still has them taken off a runner
# it reuses (Codex on #1369: an old air-1 with ios-pool would keep taking the heavy jobs).
POOL_LABELS=$CI_LABELS
# Two runners in this VM (owner, 2026-11-28), not four: four jobs at once on one VM made a 28-minute swift test run
# past its 2-hour limit (dolphin-labs batch #2689). mini-3 takes queue batches alone; mini-4 is the shared runner and
# the one simulator. mini-1 and mini-2 are retired: deregistered, their service and directory removed.
CI_RUNNERS="mini-3 mini-4"
RETIRED_RUNNERS="mini-1 mini-2"
# One runner kept for those batches alone: it carries ios-queue and nothing else of ours. Not ios-pool, so no
# dolphin-labs PR job takes it; not mini, so no dolphin-maps job (they ask for mini) takes it. A batch never
# waits behind other jobs for every Mac.
# gww-ios too (owner, 2026-12-13: "Add the extra label of course"): TestFlight uploads ask for it, and with mini-4 the
# only runner carrying it, a long dolphin-maps job held every upload for hours (dolphin-labs #5732). An upload signs
# in the same guest user's keychain as mini-4's, so either runner can take it.
QUEUE_RUNNER=mini-3
# And ios-simulator (owner, 2026-11-29: "We have other runners!"): Family's and Costume Party's Mac jobs ask for it alone,
# so mini-3 takes them when it is free; GWWKit's swift test and iPhone UI tests ask for ios-pool too, so never. (Not
# because of #1150: its WebKit hang is in every Tart VM, and jobs that need WebKit ask for bare-metal. Owner, 2026-12-14:
# keep mini-3 reserved for batches.)
# scripts/simulator-listeners.sh lists it, so its next run keeps the label.
QUEUE_LABELS=ios-queue,ios-simulator,$VM_LABEL,$FAST_LABEL,gww-ios
SIMULATOR_RUNNER=mini-4
SIMULATOR_LABEL=mini-simulator
# Shared with the MacBook's listener: jobs that may run on either Mac's simulator ask for it. Its holders are kept by
# scripts/simulator-listeners.sh; a registration here gives it to mini-4 too, so a rebuilt guest keeps it.
SHARED_SIMULATOR_LABEL=ios-simulator
# The signing runner (dolphin-labs #1891): dolphin-labs' TestFlight uploads and nothing else. Every other runner here runs
# pull requests' code, from any repository in the Default group, so only the signing runner's VM keeps the build
# keychain and ~/.ci-keychain-password. It carries gww-signing and none of the pool's labels, no pool runner carries
# gww-signing (the relabelling below removes it), and it registers in the dolphin-mac-signing runner group
# (runner-app.tf), which admits only the TestFlight workflows on dolphin-labs' main: a branch's workflow that names
# the label gets no runner. The group must exist (terraform apply) before this registers into it.
SIGNING_LABEL=gww-signing
SIGNING_GROUP=dolphin-mac-signing
SIGNING_RUNNER=""
# Rust in ci, as dolphin-labs' ci-vm.sh installs it on the MacBook's VM: rustup's own installer, pinned (its version and
# the SHA-256 rust-lang publishes for its aarch64-apple-darwin build), and the channel dolphin-labs' rust-toolchain.toml
# pins (keep in step; a build on another pin still has rustup fetch it). The targets are the device, the simulator and
# the Mac, both architectures, and wasm.
RUST_CHANNEL=1.99.1
RUSTUP_VERSION=1.29.3
RUSTUP_SHA256=63752a1919a3a4793173ec70f8f212621a7ce38ba6a246095984482f4de20f9f
RUST_TARGETS=aarch64-apple-ios,aarch64-apple-ios-sim,x86_64-apple-ios,aarch64-apple-darwin,x86_64-apple-darwin,wasm32-unknown-unknown
# The runner, pinned: dolphin-labs' ci-vm.sh's version and the SHA-256 GitHub publishes for it.
RUNNER_VERSION=2.338.0
RUNNER_SHA256=df4cebda25c86a886ed204e49fee63f5c2e7cec5f447b5c98440a826bbdf9df2

usage() {
  echo "usage: mac-vm-setup.sh ci|skevh|air-ci --lan SSH_DEST [--runners|--simulator-slots|--rust|--drop-keychain]" >&2
  echo "       mac-vm-setup.sh kidsports-ci --lan SSH_DEST --simulator-slots" >&2
  exit 2
}
VM=${1:-}
shift || true
LAN=""
RUNNERS=""
SLOTS_ONLY=""
RUST_ONLY=""
DROP_KEYCHAIN=""
while [ $# -gt 0 ]; do
  case "$1" in
    --lan) [ $# -ge 2 ] || usage; LAN=$2; shift 2 ;;
    --runners) RUNNERS=1; shift ;;
    --simulator-slots) SLOTS_ONLY=1; shift ;;
    --rust) RUST_ONLY=1; shift ;;
    --drop-keychain) DROP_KEYCHAIN=1; shift ;;
    *) usage ;;
  esac
done
[[ $LAN =~ ^[A-Za-z0-9][A-Za-z0-9.@_-]*$ ]] || usage
# The CI VMs: ci on the Mac mini, air-ci on the MacBook Air, kidsports-ci on the MacBook (--simulator-slots only, below).
ci_vm() { [ "$VM" = ci ] || [ "$VM" = air-ci ] || [ "$VM" = kidsports-ci ]; }
[ -z "$RUNNERS$SLOTS_ONLY$RUST_ONLY$DROP_KEYCHAIN" ] || ci_vm || usage
# At most one of the four modes.
[ $(( ${#RUNNERS} + ${#SLOTS_ONLY} + ${#RUST_ONLY} + ${#DROP_KEYCHAIN} )) -le 1 ] || usage
# Tart on the host, as the remote shell runs it: the mini's and the Air's at ~/.local/bin/tart, in Tart's default home.
TART='$HOME/.local/bin/tart'
case "$VM" in
  # The two guests' RAM stays resident on the host (a guest fills it with its own cache), so together they must
  # leave macOS room beside its ~7 GB wired: at 36 + 16 of 64 GB the host ran out and hung (2026-11-22, #999).
  ci) CPU=9 MEMORY_MB=28672 DISK_GB=200 DIRS='--dir=xcode:$HOME/Applications/Xcode.app:ro' ;;
  skevh) CPU=4 MEMORY_MB=16384 DISK_GB=100 DIRS='' ;;
  # The MacBook Air (M2: 4 performance and 4 efficiency cores, 24 GB, 228 GB with about 83 GB free; owner,
  # 2026-11-28: "not a personal machine"): one VM, one runner. 6 cores and 18 GB leave the host 2 cores and 6 GB.
  # A pool VM again, for the light Mac jobs only (owner, 2026-12-14: "add the air to the ci fleet", "have it run the
  # more lightweight mac jobs"): its runner air-1 carries ios-simulator and not ios-pool, so it takes the jobs that ask
  # for ios-simulator alone (Family's and Costume Party's Mac jobs, dolphin-labs apple-apps.yml), as mini-3 does, and
  # never native.yml's swift test or UI suites. `air` lets a job ask for it by name.
  # The signing runner air-sign-1 (dolphin-labs #1891, ejc3/aws #1349) is retired with it, before any identity was
  # moved here: signing stays on the mini's VM. This VM now runs pull requests' code, so signing on the Air later needs
  # a VM cloned fresh for it (the .signing-fresh marker below refuses this one).
  air-ci) CPU=6 MEMORY_MB=18432 DISK_GB=120 DIRS='--dir=xcode:$HOME/Applications/Xcode.app:ro'
    CI_RUNNERS="air-1"
    CI_LABELS="air,$VM_LABEL"
    EXTRA_LABELS=",$SHARED_SIMULATOR_LABEL"
    # air-ci-1 (dolphin-labs' ci-vm.sh, 2026-11-27) and air-sign-1 (#1891, 2026-12-06 to 12-14) ran here before.
    RETIRED_RUNNERS="air-ci-1 air-sign-1"
    QUEUE_RUNNER=""
    SIMULATOR_RUNNER=""
    ;;
  # The MacBook Pro's VM (dolphin-labs #6312): its runner macbook-kidsports-1 carries ios-simulator only, without
  # ios-pool (#1374: retired from heavyweight jobs; simulator-listeners.sh). kid-sports-highlights' scripts/ci-vm.sh created it and registered the runner, so this
  # script never clones, sizes, restarts or registers anything there: it installs the guest's disk cleaner, runner
  # keepalive, test slots, coreaudiod check and microphone decision, as in the mini's VM. Its data volume filled on
  # 2026-12-06 with no cleaner at all (ejc3/aws#1285). Tart there is Homebrew's or ~/.local/bin's, and the VM lives in
  # its own Tart home on the scratch volume.
  kidsports-ci)
    [ -n "$SLOTS_ONLY" ] || usage
    TART='/usr/bin/env TART_HOME=/Volumes/Scratch/.tart-kidsports PATH=$HOME/.local/bin:/opt/homebrew/bin:$PATH tart'
    ;;
  *) usage ;;
esac
on_host() { ssh -o BatchMode=yes -o ConnectTimeout=10 "$LAN" "$@"; }

# Existing listeners already search /usr/local/bin. Updating the tools there also works during a job.
# The same install loads (or reloads, when it changed) the admin's hourly disk cleaner LaunchAgent and the
# root coreaudiod check, runner keepalive and simulator microphone decision LaunchDaemons.
install_sim_slots() {
  tar -C "$ROOT/scripts/mac" -cf - bin/mac-build ci/sim-slot-shim ci/swift-test-shim ci/ci-disk-clean ci/ci-coreaudio-check ci/ci-runner-keepalive \
      ci/ci-simulator-microphone install-ci-sim-slots.sh |
    on_host "$TART exec -i $VM /bin/zsh -lc $(printf '%q' '
      set -e
      d=$(mktemp -d)
      trap "rm -rf -- \"$d\"" EXIT
      tar -C "$d" -xf -
      sudo /bin/sh "$d/install-ci-sim-slots.sh"
    ')"
}
if [ -n "$SLOTS_ONLY" ]; then
  install_sim_slots
  exit 0
fi

# rustup into the guest's ~/.cargo (where rustup expects itself: one installed elsewhere exits 1 after a toolchain
# install), the pinned channel and targets, and ~/.cargo/bin in .zprofile, where the runners take their PATH.
install_rust() {
  on_host "\$HOME/.local/bin/tart exec $VM /bin/zsh -lc $(printf '%q' "
    set -e
    if [ ! -x \$HOME/.cargo/bin/rustup ]; then
      curl -fsSL -o /tmp/rustup-init https://static.rust-lang.org/rustup/archive/$RUSTUP_VERSION/aarch64-apple-darwin/rustup-init
      echo '$RUSTUP_SHA256  /tmp/rustup-init' | shasum -a 256 -c - >/dev/null
      chmod +x /tmp/rustup-init
      /tmp/rustup-init -y --profile minimal --default-toolchain none --no-modify-path >/dev/null
      rm /tmp/rustup-init
    fi
    grep -q '.cargo/bin' ~/.zprofile 2>/dev/null || echo 'export PATH=\"\$HOME/.cargo/bin:\$PATH\"' >> ~/.zprofile
    export PATH=\"\$HOME/.cargo/bin:\$PATH\"
    rustup toolchain install '$RUST_CHANNEL' --profile minimal --component rustfmt,clippy --target $RUST_TARGETS >/dev/null
    echo \"   \$(rustup run '$RUST_CHANNEL' rustc --version)\"
  ")"
}
if [ -n "$RUST_ONLY" ]; then
  install_rust
  exit 0
fi

# --drop-keychain: the build keychain and its password out of a VM whose runners run pull requests' code (#1891), once
# the signing runner has taken the uploads. Refused for the signing runner's own VM.
if [ -n "$DROP_KEYCHAIN" ]; then
  [ -z "$SIGNING_RUNNER" ] || { echo "$VM is the signing runner's VM: its keychain stays" >&2; exit 2; }
  on_host "\$HOME/.local/bin/tart exec $VM /bin/zsh -lc $(printf '%q' '
    set -e
    kc=$HOME/Library/Keychains/ci.keychain-db
    if [ -f "$kc" ]; then
      security default-keychain -d user -s login.keychain
      security delete-keychain "$kc"
    fi
    rm -f "$HOME/.ci-keychain-password"
    if [ -e "$kc" ] || [ -e "$HOME/.ci-keychain-password" ]; then echo "the keychain or its password is still there" >&2; exit 1; fi
    echo "   no build keychain and no keychain password left"
  ')"
  exit 0
fi

# Steve's keys, read from Terraform's declaration so this stays in step with nextjs-dev's (one key per line).
OWNER_KEYS=""
if [ "$VM" = skevh ]; then
  OWNER_KEYS=$(python3 - "$ROOT/nextjs-user-data.tf" <<'PY'
import re, sys
text = open(sys.argv[1]).read()
block = re.search(r'\n    skevh = \[\n(.*?)\n    \]', text, re.S).group(1)
for key in re.findall(r'"((?:ssh-ed25519|sk-ssh-ed25519@openssh.com|ecdsa-sha2-nistp256|sk-ecdsa-sha2-nistp256@openssh.com) [A-Za-z0-9+/=]+)[^"]*"', block):
    print(key)
PY
)
  [ -n "$OWNER_KEYS" ] || { echo "no keys found for skevh in nextjs-user-data.tf" >&2; exit 1; }
fi

echo "1/4 $VM on $LAN"
on_host bash -s <<REMOTE
set -euo pipefail
export PATH=\$HOME/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin
command -v tart >/dev/null || { echo "no tart in ~/.local/bin on the mini (README 'The Mac mini')" >&2; exit 1; }
# No python3 here: a fresh Mac has only Apple's stub, which pops up the developer-tools installer instead of running.
if tart get "$VM" >/dev/null 2>&1; then
  echo "$VM exists; kept as it is"
else
  [ -z "$DIRS" ] || [ -d "\$HOME/Applications/Xcode.app" ] || { echo "$VM needs ~/Applications/Xcode.app on $LAN" >&2; exit 1; }
  tart clone "$BASE" "$VM"
  tart set "$VM" --cpu $CPU --memory $MEMORY_MB --disk-size $DISK_GB
  echo "$VM cloned: $CPU cores, $MEMORY_MB MB, $DISK_GB GB"
  # On the host, outside the VM: this VM was cloned from the base image by this script, so no pull request has run in it.
  if [ -n "$SIGNING_RUNNER" ]; then mkdir -p "\$HOME/.local/state/mac-vm-setup" && touch "\$HOME/.local/state/mac-vm-setup/$VM.signing-fresh"; fi
fi
REMOTE

# The signing runner's VM must be one this script cloned for signing (Codex on ejc3/aws#1243): a VM that ran pull
# requests' code (air-ci ran air-ci-1 for the pool) can hold anything a job left in the admin's home, a ~/.zprofile or a
# LaunchAgent, which would read the keychain password once the signing identities are there. The marker lives on the
# host, where no job runs. To move an existing VM over: retire its runners, `tart delete` it on the host, run this again.
if [ -n "$SIGNING_RUNNER" ] && ! on_host "test -f \$HOME/.local/state/mac-vm-setup/$VM.signing-fresh"; then
  echo "$VM was not cloned fresh for signing: it ran pull requests' code. Retire its runners, delete it on the host" \
    "(tart delete $VM) and run this again; no keychain is made in a VM a job has used." >&2
  exit 1
fi

echo "2/4 its LaunchAgent"
on_host bash -s <<REMOTE
set -euo pipefail
LABEL=com.ejcampbell.tart.$VM
PLIST=\$HOME/Library/LaunchAgents/\$LABEL.plist
# A VM first set up by dolphin-labs' ci-vm.sh (air-ci) already runs under its LaunchAgent: kept, so the VM and the job
# on its runner are not restarted, and never a second agent running the same VM.
if [ -f "\$HOME/Library/LaunchAgents/com.gamesworthwatching.ci-vm.$VM.plist" ] && [ ! -f "\$PLIST" ]; then
  echo "kept: com.gamesworthwatching.ci-vm.$VM (dolphin-labs' ci-vm.sh) already runs $VM"
  exit 0
fi
mkdir -p "\$HOME/Library/LaunchAgents" "\$HOME/Library/Logs"
DIRS="$DIRS"
DIRS=\${DIRS:+<string>\$(eval echo "\$DIRS")</string>}
cat > "\$PLIST.new" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>\$LABEL</string>
  <key>ProgramArguments</key><array>
    <string>\$HOME/.local/bin/tart</string><string>run</string><string>--no-graphics</string>\$DIRS<string>$VM</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>ProcessType</key><string>Interactive</string>
  <key>StandardOutPath</key><string>\$HOME/Library/Logs/\$LABEL.log</string>
  <key>StandardErrorPath</key><string>\$HOME/Library/Logs/\$LABEL.log</string>
</dict></plist>
PL
plutil -lint "\$PLIST.new" >/dev/null
uid=\$(id -u)
if cmp -s "\$PLIST.new" "\$PLIST" && launchctl print "gui/\$uid/\$LABEL" >/dev/null 2>&1; then
  rm -f "\$PLIST.new"; echo "unchanged and loaded"
else
  mv -f "\$PLIST.new" "\$PLIST"
  launchctl bootout "gui/\$uid/\$LABEL" 2>/dev/null || true
  launchctl bootstrap "gui/\$uid" "\$PLIST"
  echo "loaded"
fi
REMOTE

echo "3/4 waiting for the guest agent"
for _ in $(seq 1 60); do
  on_host "\$HOME/.local/bin/tart exec $VM true" >/dev/null 2>&1 && break
  sleep 5
done
on_host "\$HOME/.local/bin/tart exec $VM true" >/dev/null || { echo "$VM did not answer within five minutes" >&2; exit 3; }
# The disk was made larger than the image's: the system's APFS container takes the rest (as dolphin-labs' ci-vm.sh does;
# already the whole disk is not a failure).
on_host "\$HOME/.local/bin/tart exec $VM /bin/bash -c $(printf '%q' '
  set -e
  container=$(diskutil info / | awk -F": *" "/APFS Container:/ {print \$2}")
  store=$(diskutil apfs list $container | awk "/Physical Store/ {print \$4; exit}")
  yes | sudo diskutil repairDisk ${store%s*} >/dev/null 2>&1 || true
  out=$(sudo diskutil apfs resizeContainer $store 0 2>&1) || echo "$out" | grep -q "must be different"
  echo "   disk: $(df -h / | tail -1 | awk "{print \$2}")"
')" || { echo "growing $VM's disk failed (it can, while the guest is still booting): run this again" >&2; exit 1; }

# The image's sshd host keys are baked into ghcr.io/cirruslabs/macos-tahoe-base: every clone shares them, private
# halves included, so a pinned key would identify nothing. Each guest makes its own once (marker in /etc/ssh).
echo "   $VM's own SSH host keys"
on_host "\$HOME/.local/bin/tart exec $VM /bin/bash -c $(printf '%q' '
  set -e
  m=/etc/ssh/.host-keys-made-by-mac-vm-setup
  if [ -e $m ]; then echo "   already its own"; exit 0; fi
  sudo rm -f /etc/ssh/ssh_host_*_key /etc/ssh/ssh_host_*_key.pub
  sudo ssh-keygen -A >/dev/null
  sudo touch $m
  echo "   made"
')"

if [ -n "$OWNER_KEYS" ]; then
  echo "   $VM owner's keys"
  printf '%s\n' "$OWNER_KEYS" | on_host "\$HOME/.local/bin/tart exec -i $VM /bin/bash -c $(printf '%q' '
set -euo pipefail
BEGIN="# >>> owner keys (managed by aws scripts/mac-vm-setup.sh) >>>"
END="# <<< owner keys <<<"
AK=$HOME/.ssh/authorized_keys
mkdir -p "$HOME/.ssh" && chmod 700 "$HOME/.ssh" && touch "$AK"
keys=$(cat)
awk -v b="$BEGIN" -v e="$END" "\$0 == b { skip = 1; next } skip { if (\$0 == e) skip = 0; next } { print }" "$AK" > "$AK.new"
{ echo "$BEGIN"; printf "%s\n" "$keys"; echo "$END"; } >> "$AK.new"
if cmp -s "$AK.new" "$AK"; then rm -f "$AK.new"; else mv -f "$AK.new" "$AK"; fi
chmod 600 "$AK"
echo "   $(printf "%s\n" "$keys" | grep -c .) keys"
')"
fi

echo "4/4 the guest's SSH host key (pin it in mac-ssh-client.tf as ${VM}-mac)"
on_host "\$HOME/.local/bin/tart exec $VM cat /etc/ssh/ssh_host_ed25519_key.pub" | cut -d' ' -f1-2

[ -n "$RUNNERS" ] || exit 0

echo "runners 1/2 provision: Xcode and build tools in $VM, and the signing keychain in the signing runner's (the steps of dolphin-labs' ci-vm.sh)"
# dolphin-labs' apps/native/scripts/ci-vm.sh `provision` does this on the MacBook, but it needs python3 on the host,
# and a fresh mini has only Apple's stub (Xcode's own python3 is refused until `sudo xcodebuild -license`). The same
# steps, with nothing run as root on the host.
in_ci() { on_host "\$HOME/.local/bin/tart exec $VM /bin/zsh -lc $(printf '%q' "$1")"; }
# Xcode, the mini's copy, streamed in as a tar through tart exec (the share's virtiofs mount breaks an app bundle's
# symlinks), whole only once its marker is written after the tar ended well; again only when the mini's is another
# version or build.
want=$(on_host 'p=$HOME/Applications/Xcode.app/Contents; /usr/libexec/PlistBuddy -c "Print :CFBundleShortVersionString" $p/Info.plist; /usr/libexec/PlistBuddy -c "Print :ProductBuildVersion" $p/version.plist' | paste -sd' ' -)
[[ $want =~ ^[0-9][0-9.]*\ [0-9A-Za-z]+$ ]] || { echo "no Xcode version on the mini ($want)" >&2; exit 1; }
have=$(in_ci "cat /Applications/Xcode.app/.ci-vm-copied 2>/dev/null || true")
if [ "$have" != "$want" ]; then
  echo "   copying Xcode $want in"
  in_ci "sudo rm -rf /Applications/.xcode-incoming && sudo mkdir /Applications/.xcode-incoming"
  on_host "tar -C \$HOME/Applications -cf - Xcode.app | \$HOME/.local/bin/tart exec -i $VM /bin/zsh -lc 'sudo tar -C /Applications/.xcode-incoming -xf -'"
  in_ci "set -e; sudo rm -rf /Applications/Xcode.app; sudo mv /Applications/.xcode-incoming/Xcode.app /Applications/Xcode.app; sudo rmdir /Applications/.xcode-incoming; echo '$want' | sudo tee /Applications/Xcode.app/.ci-vm-copied >/dev/null"
fi
in_ci "
  set -e
  sudo xcode-select -s /Applications/Xcode.app/Contents/Developer
  sudo xcodebuild -license accept
  sudo xcodebuild -runFirstLaunch >/dev/null
  echo \"   \$(xcodebuild -version | head -1)\"
"
# The rest from Homebrew, which the base image carries; Node 22 ahead of any other in every login shell (the runners'
# services take their PATH from one).
in_ci "
  set -e
  brew update >/dev/null 2>&1 || true
  brew install node@22 python@3.12 xcodegen cocoapods awscli gh >/dev/null
  grep -q 'node@22/bin' ~/.zprofile 2>/dev/null || echo 'export PATH=\"/opt/homebrew/opt/node@22/bin:\$PATH\"' >> ~/.zprofile
  export PATH=\"/opt/homebrew/opt/node@22/bin:\$PATH\"
  echo \"   node \$(node --version), \$(python3.12 --version), xcodegen \$(xcodegen --version | tail -1), pod \$(pod --version)\"
"
install_rust
# A keychain of the builds' own: the runners run without a login session's unlocked keychain, so signing would ask a
# person ("User interaction is not allowed"). Its password is made here and kept only in the VM.
# Only in the signing runner's VM: every other runner runs pull requests' code, which could read the password (#1891).
if [ -n "$SIGNING_RUNNER" ]; then
  in_ci "
    set -e
    kc=\$HOME/Library/Keychains/ci.keychain-db
    if [ ! -f \$kc ]; then
      umask 077
      openssl rand -hex 24 > \$HOME/.ci-keychain-password
      security create-keychain -p \"\$(cat \$HOME/.ci-keychain-password)\" ci.keychain
    fi
    # Unlocked first: changing a locked keychain's settings asks for its password in a dialog nobody answers, and
    # tart exec waited on it until killed (2026-11-28, the keychain having locked after its 6 hours).
    security unlock-keychain -p \"\$(cat \$HOME/.ci-keychain-password)\" \$kc
    security set-keychain-settings -lut 21600 \$kc
    security list-keychains -d user -s \$kc \$(security list-keychains -d user | tr -d '\"' | grep -v ci.keychain)
    security default-keychain -d user -s \$kc
    echo '   signing keychain ready'
  "
fi

install_sim_slots

# A retired runner still holding a job stops the run here, before anything registers (#1120): its replacement must not
# start beside it in the same VM. Read-only; the retirement itself runs after the registrations' checks, below.
for name in $RETIRED_RUNNERS; do
  registration="/Users/admin/runners/$name/.runner"
  present=$(in_ci "if test -f '$registration'; then echo yes; else echo no; fi")
  case "$present" in yes|no) ;; *) echo "could not check $name's registration" >&2; exit 1 ;; esac
  [[ $present == yes ]] || continue
  id=$(on_host "\$HOME/.local/bin/tart exec $VM cat $registration" |
    python3 -c 'import json, sys; print(json.load(sys.stdin.buffer)["agentId"])')
  [[ $id =~ ^[1-9][0-9]*$ ]] || { echo "no runner id in $registration" >&2; exit 1; }
  if [[ $(gh api "orgs/$CI_ORG/actions/runners/$id" --jq .busy 2>/dev/null || echo gone) == true ]]; then
    echo "   $name: running a job; run this again once it ends (its replacement is not registered yet)" >&2
    exit 4
  fi
done

echo "runners 2/2 registrations"
on_host "\$HOME/.local/bin/tart exec $VM /bin/zsh -lc $(printf '%q' "
  set -e
  mkdir -p ~/runners && cd ~/runners
  tarball=actions-runner-osx-arm64-$RUNNER_VERSION.tar.gz
  # Kept only once its checksum matches: a cut-off or wrong download is never the file a re-run finds.
  ok() { echo '$RUNNER_SHA256  '\$1 | shasum -a 256 -c - >/dev/null 2>&1; }
  if ! ok \$tarball; then
    rm -f \$tarball \$tarball.part
    curl -fsSLo \$tarball.part https://github.com/actions/runner/releases/download/v$RUNNER_VERSION/\$tarball
    ok \$tarball.part || { rm -f \$tarball.part; echo \"runner \$tarball did not match its pinned sha256\" >&2; exit 1; }
    mv -f \$tarball.part \$tarball
  fi
")"
registered_ids=""
for name in $CI_RUNNERS; do
  labels=$CI_LABELS
  group=""
  [[ $name == "$QUEUE_RUNNER" ]] && labels=$QUEUE_LABELS
  labels+=${EXTRA_LABELS:-}
  if [[ $name == "$SIGNING_RUNNER" ]]; then labels=$SIGNING_LABEL; group=" --runnergroup $SIGNING_GROUP"; fi
  if [[ $name == "$SIMULATOR_RUNNER" ]]; then
    labels+=",$AUDIO_LABEL,$SIMULATOR_LABEL,$SHARED_SIMULATOR_LABEL"
    # One listener must serve every simulator-testing job across repositories. Refuse a conflicting
    # assignment rather than modifying another operator's runner.
    slot=$(gh api --paginate "orgs/$CI_ORG/actions/runners?per_page=100" --jq "
      .runners[] | any(.labels[]; (.name | ascii_downcase) == \"$SIMULATOR_LABEL\") as \$holds
      | select(.name == \"$name\" or \$holds) | [.id,.name,.status,.busy,\$holds] | @tsv")
    IFS=$'\t' read -r slot_id slot_name slot_status slot_busy slot_labeled <<< "$slot"
    if [[ -n $slot && ( $slot_name != "$name" || $slot == *$'\n'* ) ]]; then
      echo "$SIMULATOR_LABEL has a conflicting registration; check the organization runners" >&2; exit 1
    fi
  fi
  registration="/Users/admin/runners/$name/.runner"
  # A failed SSH or guest command must not be mistaken for a missing registration.
  registered=$(in_ci "if test -f '$registration'; then echo yes; else echo no; fi")
  case "$registered" in yes|no) ;; *) echo "could not check $name's registration" >&2; exit 1 ;; esac
  if [[ $registered == yes ]]; then
    # Its labels are brought to what this script says after every runner is checked, so a conflict found later
    # changes nothing (a registration is not redone for a label).
    id=$(on_host "\$HOME/.local/bin/tart exec $VM cat $registration" |
      python3 -c 'import json, sys; print(json.load(sys.stdin.buffer)["agentId"])')
    [[ $id =~ ^[1-9][0-9]*$ ]] || { echo "no runner id in $registration" >&2; exit 1; }
    registered_ids+=" $name:$id:$labels"
    if [[ $name == "$SIMULATOR_RUNNER" ]]; then
      # The runner's JSON may start with a UTF-8 BOM. Use its actual id even after a rebuild.
      runner_id=$(on_host "\$HOME/.local/bin/tart exec $VM cat $registration" |
        python3 -c 'import json, sys; print(json.load(sys.stdin.buffer)["agentId"])')
      [[ $runner_id =~ ^[1-9][0-9]*$ && $runner_id == "$slot_id" ]] ||
        { echo "GitHub registration does not match $registration" >&2; exit 1; }
      if [[ $slot_labeled == false ]]; then
        gh api -X POST "orgs/$CI_ORG/actions/runners/$runner_id/labels" -f "labels[]=$SIMULATOR_LABEL" --silent
      fi
    fi
    echo "   $name: already registered"
    continue
  fi
  if [[ $name == "$SIMULATOR_RUNNER" && -n $slot ]]; then
    # A rebuilt guest can reclaim its own offline registration. Leave an active listener running.
    [[ $slot_status == offline && $slot_busy == false ]] ||
      { echo "$name is in use; check the organization registration before replacing it" >&2; exit 1; }
  fi
  # A token per runner (they last an hour), on stdin from here on: ssh -> tart exec -> config.sh. Minted first, so a
  # refusal (no admin:org) stops here instead of handing config.sh an empty token.
  token=$(gh api -X POST "orgs/$CI_ORG/actions/runners/registration-token" --jq .token) && [ -n "$token" ] ||
    { echo "no registration token for $CI_ORG: gh needs the admin:org scope (gh auth refresh -h github.com -s admin:org)" >&2; exit 1; }
  printf '%s' "$token" |
    on_host "\$HOME/.local/bin/tart exec -i $VM /bin/zsh -lc $(printf '%q' "
      set -e
      token=\$(cat)
      mkdir -p ~/runners/$name && cd ~/runners/$name
      [ -x ./config.sh ] || tar xzf ../actions-runner-osx-arm64-$RUNNER_VERSION.tar.gz
      ./config.sh --unattended --url https://github.com/$CI_ORG --token \"\$token\" --name $name --labels $labels$group --work _work --replace >/dev/null
      ./svc.sh install >/dev/null
      ./svc.sh start >/dev/null
    ")"
  unset token
  echo "   $name: registered at $CI_ORG ($labels)"
done

# Each runner registered before: the labels this script manages (POOL_LABELS, CI_LABELS, QUEUE_LABELS, SIGNING_LABEL and AUDIO_LABEL) made what
# its line above says, by the API. Only those it should not have are removed and only missing ones added; the simulator
# labels are mini-4's own, kept above. Plain words, not an associative array: the Mac's /bin/bash is 3.2.
managed=""
for label in ${POOL_LABELS//,/ } ${CI_LABELS//,/ } ${QUEUE_LABELS//,/ } $SIGNING_LABEL $AUDIO_LABEL; do
  [[ ,$managed, == *,$label,* ]] || managed+=${managed:+,}$label
done
for entry in $registered_ids; do
  name=${entry%%:*}; rest=${entry#*:}; id=${rest%%:*}; want=${rest#*:}
  current=$(gh api "orgs/$CI_ORG/actions/runners/$id" --jq '[.labels[].name] | join(",")')
  for label in ${managed//,/ }; do
    [[ ,$want, == *,$label,* ]] && continue
    if [[ ,$current, == *,$label,* ]]; then
      gh api -X DELETE "orgs/$CI_ORG/actions/runners/$id/labels/$label" --silent
    fi
  done
  for label in ${want//,/ }; do
    [[ ,$managed, == *,$label,* ]] || continue
    [[ ,$current, == *,$label,* ]] && continue
    gh api -X POST "orgs/$CI_ORG/actions/runners/$id/labels" -f "labels[]=$label" --silent
  done
  if [[ $name == "$QUEUE_RUNNER" ]]; then echo "   $name: labels $QUEUE_LABELS"; fi
done

# Retired runners: deregistered cleanly, so no job is offered to a runner that is gone and no label is left with only a
# dead holder (every label a workflow asks for stays on mini-3, mini-4 or the MacBook). One running a job is left for a
# re-run once it ends.
retire_pending=""
for name in $RETIRED_RUNNERS; do
  registration="/Users/admin/runners/$name/.runner"
  present=$(in_ci "if test -f '$registration'; then echo yes; else echo no; fi")
  case "$present" in yes|no) ;; *) echo "could not check $name's registration" >&2; exit 1 ;; esac
  if [[ $present == no ]]; then echo "   $name: retired"; continue; fi
  id=$(on_host "\$HOME/.local/bin/tart exec $VM cat $registration" |
    python3 -c 'import json, sys; print(json.load(sys.stdin.buffer)["agentId"])')
  [[ $id =~ ^[1-9][0-9]*$ ]] || { echo "no runner id in $registration" >&2; exit 1; }
  if [[ $(gh api "orgs/$CI_ORG/actions/runners/$id" --jq .busy 2>/dev/null || echo gone) == true ]]; then
    echo "   $name: running a job; run this again to retire it once that ends" >&2
    retire_pending=1
    continue
  fi
  token=$(gh api -X POST "orgs/$CI_ORG/actions/runners/remove-token" --jq .token) && [ -n "$token" ] ||
    { echo "no removal token for $CI_ORG: gh needs the admin:org scope" >&2; exit 1; }
  # A failed removal in the guest (GitHub unreachable from it) must not stop the run: the registration is then deleted
  # from here, and the other retired runner is still handled. The directory goes either way, so a later run does not
  # retry a removal that already happened.
  if ! printf '%s' "$token" |
    on_host "\$HOME/.local/bin/tart exec -i $VM /bin/zsh -lc $(printf '%q' "
      set -e
      token=\$(cat)
      cd ~/runners/$name
      ./svc.sh stop >/dev/null 2>&1 || true
      ./svc.sh uninstall >/dev/null 2>&1 || true
      rc=0
      ./config.sh remove --token \"\$token\" >/dev/null || rc=\$?
      cd .. && rm -rf $name
      exit \$rc
    ")"; then
    echo "   $name: config.sh remove failed in the guest; deregistering from the host" >&2
  fi
  unset token
  # A registration config.sh could not remove: removed from here.
  if gh api "orgs/$CI_ORG/actions/runners/$id" --jq .id >/dev/null 2>&1; then
    gh api -X DELETE "orgs/$CI_ORG/actions/runners/$id" --silent
  fi
  echo "   $name: retired"
done
[[ -z $retire_pending ]] || exit 4
