#!/bin/zsh
# Runs ON the Mac, from scripts/mac-setup.sh, with the unpacked bin/ directory as $1. Idempotent:
# rerunning puts every file back. Never restarts, kills or relaunches anything, except a running Peekaboo of an
# older version when the second argument is --update-peekaboo (scripts/mac/peekaboo-install.sh).
set -euo pipefail
src=${1:?usage: install.zsh STAGING_DIR [--build-only|--update-peekaboo]}
mode=${2:-}
bin=$HOME/.local/bin
state=$HOME/.local/state
backup=$state/mac-setup/backups
mkdir -p "$bin" "$backup"
chmod 700 "$state/mac-setup" "$backup"

[ "$(uname -sm)" = "Darwin arm64" ] || { echo "mac-setup: this is for an Apple silicon Mac (Darwin arm64)" >&2; exit 1; }

# The machine's ~/AGENTS.md: its template ($2) and what is on the machine now, rewritten hourly by a
# LaunchAgent so the attached devices it lists stay current. $1: mini or mac.
agents_md() {
  local share=$HOME/.local/share/mac-setup agent=$HOME/Library/LaunchAgents/com.ejc3.mac-agents-md.plist
  mkdir -p "$share"
  install -m 644 "$2" "$share/.AGENTS.template.md.new" && mv -f "$share/.AGENTS.template.md.new" "$share/AGENTS.template.md"
  print -r -- "$1" > "$share/host"
  mkdir -p "${agent:h}"
  cat > "$agent.new" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.ejc3.mac-agents-md</string>
  <key>ProgramArguments</key><array><string>$bin/mac-agents-md</string></array>
  <key>StartInterval</key><integer>3600</integer>
  <key>RunAtLoad</key><true/>
</dict></plist>
PLIST
  mv -f "$agent.new" "$agent"
  # Loaded once; a later setup changes only the files it reads.
  launchctl print "gui/$(id -u)/com.ejc3.mac-agents-md" >/dev/null 2>&1 \
    || launchctl bootstrap "gui/$(id -u)" "$agent" 2>/dev/null \
    || echo "mac-setup: the AGENTS.md LaunchAgent is not loaded (no GUI session); it loads at the next login" >&2
  "$bin/mac-agents-md"
}

# A Mac that hosts a CI runner's VM never sleeps while it is on AC (#1284): on 2026-12-06 the Air took a job, entered
# 'Maintenance Sleep' on AC 3 minutes later for 16 minutes, and GitHub cancelled the job ("lost communication"). The
# power settings need root (sudo pmset), which setup does not have, so a LaunchAgent holds a caffeinate -s assertion
# (no system sleep while on AC; -s does nothing on battery, so an unplugged Air still sleeps) for as long as the user is logged in, restarted if it ever exits. The pmset
# settings are still checked, and the fix printed, because the assertion lasts only while the session does.
runner_host_awake() {
  local label=com.ejc3.runner-host-awake agent=$HOME/Library/LaunchAgents/com.ejc3.runner-host-awake.plist
  mkdir -p "${agent:h}"
  cat > "$agent.new" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$label</string>
  <key>ProgramArguments</key><array><string>/usr/bin/caffeinate</string><string>-s</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
</dict></plist>
PLIST
  # launchd keeps the definition it loaded: a changed plist is reloaded (this restarts only caffeinate).
  if ! cmp -s "$agent.new" "$agent"; then
    mv -f "$agent.new" "$agent"
    launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
    # bootout returns before launchd has removed the job (it stops caffeinate first); wait so the bootstrap below runs.
    local tries=0
    while launchctl print "gui/$(id -u)/$label" >/dev/null 2>&1; do
      (( ++tries <= 60 )) || { echo "mac-setup: the old keep-awake LaunchAgent did not unload within 30 seconds" >&2; return 1; }
      sleep 0.5
    done
  else
    rm -f "$agent.new"
  fi
  launchctl print "gui/$(id -u)/$label" >/dev/null 2>&1 \
    || launchctl bootstrap "gui/$(id -u)" "$agent" 2>/dev/null \
    || echo "mac-setup: the keep-awake LaunchAgent is not loaded (no GUI session); it loads at the next login" >&2
  local ac
  ac=$(pmset -g custom 2>/dev/null | sed -n '/^AC Power:/,/^[^ ]/p' | awk '$1 == "sleep" || $1 == "standby" || $1 == "powernap" {print $1 "=" $2}' | tr '\n' ' ')
  if [[ " $ac" != *" sleep=0 "* || " $ac" == *" standby=1 "* || " $ac" == *" powernap=1 "* ]]; then
    echo "mac-setup: WARNING: this Mac hosts a CI runner and may sleep on AC ($ac); run: sudo pmset -c sleep 0 standby 0 powernap 0 disksleep 0" >&2
  fi
}

# The owner's Claude Code hook that answers Bash approval prompts. mac-setup.sh sends the script to the owner's Macs only.
# The Command Line Tools' own python3 first: /usr/bin/python3 is a stub that fails while the selected Xcode's licence is
# not accepted (the Air).
allow_bash_hook() {
  [[ -f $src/claude-allow-bash-hook.py ]] || return 0
  local python=/Library/Developer/CommandLineTools/usr/bin/python3
  [[ -x $python ]] || python=/usr/bin/python3
  "$python" -I "$src/claude-allow-bash-hook.py" \
    || { echo "mac-setup: the Bash approval hook is not installed (see above); everything else is" >&2; return 1; }
}

tools=(mac-build mac-build-shim mac-device)
if [[ $mode = --build-only ]]; then
  mkdir -p -m 700 "$HOME/agent-work"
  chmod 700 "$HOME/agent-work"
  tools+=(mac-agents-md)
  # The Tart VM whose CI runners share this Mac's cores: mac-build lets one build at a time run beside a CI job there.
  mkdir -p "$HOME/.config/mac-setup"
  print -r -- ci > "$HOME/.config/mac-setup/ci-vm"
else
  tools+=(mac-gui mac-lease peekaboo mac-agents-md)
  # A hand-made peekaboo wrapper predates this; keep the first copy we replace.
  if [ -f "$bin/peekaboo" ] && ! grep -q 'ejc3/aws scripts/mac-setup.sh' "$bin/peekaboo" && [ ! -e "$backup/peekaboo" ]; then
    cp -p "$bin/peekaboo" "$backup/peekaboo"
  fi
fi

for f in "${tools[@]}"; do
  install -m 755 "$src/bin/$f" "$bin/.$f.new"
  mv -f "$bin/.$f.new" "$bin/$f"
done
# The build cap's shims: ~/.local/bin is first on PATH in every SSH session (~/.zshenv).
for t in swift xcodebuild xcrun; do
  if [ -e "$bin/$t" ] && [ ! -L "$bin/$t" ]; then
    echo "mac-setup: $bin/$t exists and is not our shim; leaving it" >&2
    continue
  fi
  ln -sfn mac-build-shim "$bin/$t"
done

# ~/.local/bin first on PATH in every zsh, non-interactive SSH sessions included: a managed block at the
# end of ~/.zshenv, whatever else the file does to PATH (otherwise /usr/bin/swift would bypass the cap).
/bin/sh "$src/set-zshenv.sh" "$HOME/.zshenv" "$mode"
if [[ -f "$src/antigravity-install.sh" ]]; then
  /bin/bash "$src/antigravity-install.sh"
  /usr/bin/perl "$src/antigravity-owner-models.pl"
fi
for t in swift xcodebuild xcrun; do
  got=$(env -i HOME="$HOME" PATH=/usr/bin:/bin:/usr/sbin:/sbin /bin/zsh -c "command -v $t")
  [ "$got" = "$bin/$t" ] || { echo "mac-setup: a non-interactive zsh finds $t at $got, not $bin/$t" >&2; exit 1; }
done

if [[ $mode = --build-only ]]; then
  # The iOS app toolchain on the host (pinned, under ~/agent-tools), and the machine's AGENTS.md: the
  # template from this repository and what is on the machine now, rewritten hourly by a LaunchAgent so
  # the attached devices it lists stay current.
  /bin/zsh "$src/ios-toolchain.zsh"
  # tmux for agents' long-running sessions on the host: the toolchain's copy, first on PATH like the other tools.
  if [ -e "$bin/tmux" ] && [ ! -L "$bin/tmux" ]; then
    echo "mac-setup: $bin/tmux exists and is not our link; leaving it" >&2
  else
    ln -sfn "$HOME/agent-tools/tmux/bin/tmux" "$bin/tmux"
  fi
  # The root daemon that finishes Xcode's setup after an update needs an administrator to install, so this only says when
  # it is missing or not this version.
  cmp -s "$src/xcode-setup" /Library/com.ejc3.xcode-setup/xcode-setup \
    || echo "mac-setup: WARNING: Xcode's setup daemon is missing or not this version; use a separate local administrator account at the mini. See README, 'Xcode updates on the mini'." >&2
  agents_md mini "$src/mini-AGENTS.md"
  runner_host_awake
  echo "mac-setup: ~/AGENTS.md written (and hourly); the iOS toolchain is in ~/agent-tools (source ~/agent-tools/env.zsh)"
  echo "mac-setup: build tools ready in $bin; create each workspace with mktemp -d ~/agent-work/task.XXXXXXXX"
  "$bin/mac-build" --status
  allow_bash_hook
  exit 0
fi

# Builds use Xcode, not the Command Line Tools (xcodebuild refuses to run under the CLT, and SwiftPM
# then misses the platform SDKs). Only switches when Xcode is installed and the CLT is selected.
if [ -d /Applications/Xcode.app/Contents/Developer ] && [ "$(xcode-select -p)" != /Applications/Xcode.app/Contents/Developer ]; then
  if sudo -n true 2>/dev/null; then
    sudo -n xcode-select -s /Applications/Xcode.app/Contents/Developer
    echo "mac-setup: xcode-select now points at /Applications/Xcode.app"
  else
    echo "mac-setup: WARNING: xcode-select points at $(xcode-select -p) and sudo needs a password; run: sudo xcode-select -s /Applications/Xcode.app" >&2
  fi
fi

# Xcode's DerivedData on the disk ~/.config/mac-setup/deriveddata names, when that file exists and the disk is
# mounted; Xcode's default is ~/Library/Developer/Xcode/DerivedData, on the internal disk. It is a user default,
# so it applies to Xcode and to every xcodebuild run without -derivedDataPath.
dd_file=$HOME/.config/mac-setup/deriveddata
if [ -r "$dd_file" ]; then
  dd=$(<"$dd_file")
  if [ -n "$dd" ] && [ -d "${dd:h}" ] && mkdir -p "$dd"; then
    if [ "$(defaults read com.apple.dt.Xcode IDECustomDerivedDataLocation 2>/dev/null)" != "$dd" ]; then
      defaults write com.apple.dt.Xcode IDECustomDerivedDataLocation "$dd"
      echo "mac-setup: Xcode's DerivedData now goes to $dd"
    fi
  else
    echo "mac-setup: WARNING: $dd_file names $dd, whose disk is not mounted; DerivedData left where it is" >&2
  fi
fi

# Only the MacBook alias receives the mac-artifact-clean installer and payload.
if [[ -f $src/install-artifact-cleaner.py ]]; then
  /usr/bin/python3 "$src/install-artifact-cleaner.py" "$src"
fi

# The pinned Peekaboo app and CLI, and its LaunchAgent (the wrapper above runs its CLI).
if [ "$mode" = --update-peekaboo ]; then
  /bin/sh "$src/peekaboo-install.sh" --update-running
else
  /bin/sh "$src/peekaboo-install.sh"
fi

# mac-setup.sh sends exactly one of the desktop templates: the owner's MacBook Pro or MacBook Air, or a family member's.
if [ -f "$src/member-mac-AGENTS.md" ]; then
  agents_md member "$src/member-mac-AGENTS.md"
elif [ -f "$src/air-AGENTS.md" ]; then
  agents_md mac "$src/air-AGENTS.md"
  # The Air hosts the air-ci VM (its signing runner).
  runner_host_awake
else
  agents_md mac "$src/mac-AGENTS.md"
fi
echo "mac-setup: installed mac-gui, mac-lease, mac-build (+ swift/xcodebuild/xcrun shims), peekaboo, mac-agents-md into $bin; ~/AGENTS.md written (and hourly)"
"$bin/mac-lease" status | sed 's/^/mac-setup: desktop lease: /'
"$bin/mac-build" --status | sed 's/^/mac-setup: build /'
allow_bash_hook
