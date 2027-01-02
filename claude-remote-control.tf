# Boot-time Claude remote control for the two metal development hosts.
#
# Colton and Connor each have a claude-rc@ unit because they are separate Unix users and
# therefore own separate tmux servers -- each in a private socket directory under that
# user's home (TMUX_TMPDIR), visible only to that user. All metal repositories belong to
# ubuntu and share ubuntu's one tmux server, so they must share one systemd cgroup too.
# Independent per-repo units would make whichever unit created tmux own the server; stopping
# that unit would then kill every other repository's Claude session.
locals {
  metal_claude_remote_control = <<-SETUP
# The managed boot service needs t-claude's argument-passthrough support, so systemd gets
# its own copy rather than depending on a user's interactive one.
#
# Tracks main, deliberately unpinned. t-claude is ours: fixes land upstream and should reach
# every box on the next setup run, which is how the empty-picker fix arrived. A commit pin
# plus a sha256 was worse than nothing here -- the two constants have to be updated in
# lockstep, and when only the commit was bumped the download failed its hash check, fell
# through to "keeping verified installed copy", and would have frozen these boxes on the old
# version while printing a reassuring message.
#
# Integrity is still checked, just not against a constant that rots: a truncated or garbled
# download fails `zsh -n`, and the previous copy is kept instead.
install -d -m 755 /usr/local/lib/fcvm
# Exact collaboration origins for the metal tracker, boot launcher and watcher. Publish first so
# an already-running watcher sees the policy when it re-execs the updated script in the same PID.
policy_tmp=$(mktemp /usr/local/lib/fcvm/.claude-collaboration-repos.XXXXXXXX) || exit 1
cat > "$policy_tmp" <<'METALREPOS' || exit 1
dolphin-labs-hq/dolphin-labs
dolphin-labs-hq/dolphin-maps
METALREPOS
chmod 644 "$policy_tmp" && mv -f "$policy_tmp" /usr/local/lib/fcvm/claude-collaboration-repos || exit 1

# Install the gate before publishing or starting the launcher that calls it.
${local.agent_session_sync_install}

TCLAUDE_SYSTEM=/usr/local/lib/fcvm/t-claude.zsh
TCLAUDE_TMP=$(mktemp)
if curl -fsSL --retry 3 \
  "https://raw.githubusercontent.com/ejc3/t-claude/main/t-claude.zsh" \
  -o "$TCLAUDE_TMP" \
  && [ -s "$TCLAUDE_TMP" ] \
  && zsh -n "$TCLAUDE_TMP" 2>/dev/null; then
  install -m 644 -o root -g root "$TCLAUDE_TMP" "$TCLAUDE_SYSTEM"
elif [ -s "$TCLAUDE_SYSTEM" ]; then
  echo "fcvm-claude: t-claude download failed or was malformed; keeping the installed copy"
else
  echo "WARNING: fcvm-claude has no usable t-claude; boot service will stay skipped" >&2
fi
rm -f "$TCLAUDE_TMP"

# Interactive t-claude use marks the folder for interactive use: claude-interactive in its git dir, the
# marker agent-active-dirs and agent-session-sync read (a linked worktree has its own git dir, so it is
# marked on its own). The git dir is never tracked, so the marker never shows in git status.
cat > /usr/local/bin/fcvm-claude-track <<'TRACKER'
#!/bin/bash
set -uo pipefail

export HOME=/home/ubuntu
export PATH=/home/ubuntu/.local/bin:/usr/local/bin:/usr/bin:/bin
candidate="$1"
repo=$(git -C "$candidate" rev-parse --show-toplevel 2>/dev/null) || exit 0
case "$repo" in
  /home/ubuntu/*) ;;
  *) exit 0 ;;
esac

origin=$(git -C "$repo" remote get-url origin 2>/dev/null) || exit 0
/usr/local/bin/agent-session-sync --check-metal-origin "$origin" || exit 0

gitdir=$(git -C "$repo" rev-parse --absolute-git-dir 2>/dev/null) || exit 0
touch "$gitdir/claude-interactive"
TRACKER
chmod 755 /usr/local/bin/fcvm-claude-track

# The interactive function remains the upstream t-claude implementation, with one small
# host-local bookkeeping call in front. The boot launcher sources the pinned implementation
# directly and therefore does not refresh these markers merely because the machine booted.
cat > /home/ubuntu/.config/fcvm-t-claude.zsh <<'WRAPPER'
# Use the same verified implementation as the boot service. Otherwise an upstream
# session-key change could make interactive t-claude miss the already-running window.
if [ -r /usr/local/lib/fcvm/t-claude.zsh ]; then
  source /usr/local/lib/fcvm/t-claude.zsh
  functions[_fcvm_t_claude_impl]="$${functions[t-claude]}"
elif (( ! $+functions[_fcvm_t_claude_impl] && $+functions[t-claude] )); then
  functions[_fcvm_t_claude_impl]="$${functions[t-claude]}"
fi
if (( $+functions[_fcvm_t_claude_impl] )); then
  t-claude() {
    /usr/local/bin/fcvm-claude-track "$PWD" >/dev/null 2>&1 || true
    _fcvm_t_claude_impl "$@"
  }
fi
WRAPPER
chown ubuntu:ubuntu /home/ubuntu/.config/fcvm-t-claude.zsh
grep -qxF '[ -f ~/.config/fcvm-t-claude.zsh ] && source ~/.config/fcvm-t-claude.zsh' \
  /home/ubuntu/.zshrc \
  || printf '%s\n' '[ -f ~/.config/fcvm-t-claude.zsh ] && source ~/.config/fcvm-t-claude.zsh' \
    >> /home/ubuntu/.zshrc
# ubuntu's tmux server lives in its own private socket directory (~/.local/state/tmux, mode 0700),
# falling back to /tmp only while a pre-migration /tmp/tmux-<uid> server is still live. Created as
# ubuntu so intermediate parent directories under /home/ubuntu are never root-owned.
sudo -u ubuntu -H bash -c 'mkdir -p "$HOME/.config" "$HOME/.local/state/tmux" && chmod 700 "$HOME/.local/state/tmux"'
cat > /home/ubuntu/.config/tmux-tmpdir.sh <<'TMUXSH'
${local.tmux_tmpdir_sh}TMUXSH
chown ubuntu:ubuntu /home/ubuntu/.config/tmux-tmpdir.sh
chmod 644 /home/ubuntu/.config/tmux-tmpdir.sh
for _rc in /home/ubuntu/.zshenv /home/ubuntu/.zshrc /home/ubuntu/.bashrc /home/ubuntu/.profile; do
  sudo -u ubuntu -H touch "$_rc"
  grep -qxF '[ -f "$HOME/.config/tmux-tmpdir.sh" ] && . "$HOME/.config/tmux-tmpdir.sh"' "$_rc" \
    || printf '%s\n' '[ -f "$HOME/.config/tmux-tmpdir.sh" ] && . "$HOME/.config/tmux-tmpdir.sh"' >> "$_rc"
  chown ubuntu:ubuntu "$_rc"
done
unset _rc

# Launch the folders with session activity in the last 30 days (owner, 2026-10-13): a person prompted
# a Claude conversation there, or it was marked for interactive use (claude-interactive in its git dir).
# The rule is /usr/local/bin/agent-active-dirs (scripts/agent-active-dirs.py), shared with nextjs-dev's
# agents-start and agent-session-sync's post-reboot launch. A folder nobody prompted stays closed. Linked
# worktrees count as their own folders; the origin allowlist below still applies.
cat > /usr/local/bin/fcvm-claude-active-repos <<'LAUNCHER'
#!/bin/bash
set -uo pipefail

export HOME=/home/ubuntu
export PATH=/home/ubuntu/.local/bin:/home/ubuntu/.npm-global/bin:/usr/local/bin:/usr/bin:/bin
# ubuntu's own tmux server (private ~/.local/state/tmux, falling back to /tmp only while a live
# pre-migration server still holds /tmp/tmux-<uid>/default).
if [ -f "$HOME/.config/tmux-tmpdir.sh" ]; then
  . "$HOME/.config/tmux-tmpdir.sh"
elif [ -z "$${TMUX_TMPDIR:-}" ]; then
  _tmux_uid=$(id -u)
  _tmux_bin=""
  for _tmux_cand in "$HOME/.local/bin/tmux-scroll" /usr/local/bin/tmux-scroll "$HOME/.local/bin/tmux" /usr/local/bin/tmux; do
    if [ -x "$_tmux_cand" ]; then _tmux_bin="$_tmux_cand"; break; fi
  done
  [ -n "$_tmux_bin" ] || _tmux_bin="$(command -v tmux-scroll 2>/dev/null || command -v tmux 2>/dev/null || true)"
  if [ ! -S "$HOME/.local/state/tmux/tmux-$_tmux_uid/default" ] && [ -S "/tmp/tmux-$_tmux_uid/default" ] \
     && [ -n "$_tmux_bin" ] && TMUX_TMPDIR=/tmp "$_tmux_bin" list-sessions >/dev/null 2>&1; then
    export TMUX_TMPDIR=/tmp
  else
    mkdir -p "$HOME/.local/state/tmux" && chmod 700 "$HOME/.local/state/tmux"
    export TMUX_TMPDIR="$HOME/.local/state/tmux"
  fi
  unset _tmux_uid _tmux_bin _tmux_cand
fi
STATE="$HOME/.local/state/fcvm-claude"
REPOS=$(mktemp)
trap 'rm -f "$REPOS"' EXIT

# Pre-accept Claude Code's per-directory trust prompt for a repo we are about to
# launch in. Without this the agent starts, prints "Is this a project you created or
# one you trust?", and waits forever for a keypress nobody will send: the session
# looks alive in tmux but never finishes starting, so it never registers with remote
# control and never appears in the client. 16 of 50 sessions were wedged exactly this
# way on 2026-08-12.
#
# The flag lives in ~/.claude.json under projects["<abs path>"].hasTrustDialogAccepted.
# We only ever set it for paths this launcher itself selected -- repos that already
# passed the origin allowlist above -- so this does not blanket-trust the filesystem.
#
# Written via a temp file + atomic rename, and re-read immediately before each write,
# because Claude Code rewrites this file itself; a read-modify-write held open across
# the whole loop would clobber concurrent updates.
trust_repo() {
  local repo="$1"
  python3 - "$repo" <<'TRUSTPY'
import json, os, sys, tempfile

repo = sys.argv[1]
path = os.path.expanduser("~/.claude.json")
try:
    with open(path) as fh:
        cfg = json.load(fh)
except (OSError, ValueError):
    return_code = 0
    sys.exit(0)          # no config yet: Claude will create it and ask once

projects = cfg.setdefault("projects", {})
entry = projects.setdefault(repo, {})
if entry.get("hasTrustDialogAccepted") is True:
    sys.exit(0)          # already trusted, leave the file untouched
entry["hasTrustDialogAccepted"] = True

d = os.path.dirname(path)
fd, tmp = tempfile.mkstemp(dir=d, prefix=".claude.json.")
try:
    with os.fdopen(fd, "w") as fh:
        json.dump(cfg, fh, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
except Exception:
    os.unlink(tmp)
    raise
TRUSTPY
}

add_repo() {
  local candidate="$1" repo origin
  [ -d "$candidate" ] || return 0
  repo=$(git -C "$candidate" rev-parse --show-toplevel 2>/dev/null) || return 0
  case "$repo" in
    /home/ubuntu/*) ;;
    *) return 0 ;;
  esac

  # A linked worktree shares its main checkout's origin, so the allowlist below covers it too.
  origin=$(git -C "$repo" remote get-url origin 2>/dev/null) || return 0
  /usr/local/bin/agent-session-sync --check-metal-origin "$origin" || return 0
  printf '%s\n' "$repo" >> "$REPOS"
}

while IFS= read -r folder; do
  add_repo "$folder"
done < <(/usr/local/bin/agent-active-dirs --home "$HOME" 2>/dev/null)

sort -u "$REPOS" -o "$REPOS"
mkdir -p "$STATE"
# The exact folders this boot opens windows for. fcvm-codex-seed.service reads it, so Codex
# gets a thread in the same set and the two can never disagree.
cp "$REPOS" "$STATE/repos"
if [ ! -s "$REPOS" ]; then
  echo "fcvm-claude: no host-local repositories are currently active"
  printf 'ready=0 failed=0 at=%s\n' "$(date -Is)" > "$STATE/last-start"
  exit 0
fi

# Trust EVERY selected repo before launching ANY of them. Doing it per-repo inside the
# launch loop is not enough: a Claude started for an earlier repo has already read
# ~/.claude.json, and when it later writes the file back it drops entries added after
# that read -- which silently undid the trust for the last repos in the list (observed
# with dolphin-labs on 2026-08-12). Seeding the whole set first means every instance
# reads a file that already contains all of them.
while IFS= read -r repo; do
  trust_repo "$repo" || echo "fcvm-claude: WARNING could not pre-accept trust for $repo"
done < "$REPOS"

ready_count=0
failed_count=0
while IFS= read -r repo; do
  # Keep retired folders in the list for Codex, but leave them out of the Claude readiness totals.
  if [ -x /usr/local/bin/agent-session-sync ]; then
    /usr/local/bin/agent-session-sync --check-claude-rc "$repo" || continue
  fi

  # Idempotent safety net: a no-op when the bulk pass above already trusted this repo.
  trust_repo "$repo" || true

  # t-claude intentionally tries to attach after creating/reusing its tmux window. There
  # is no terminal under systemd, so that final attach fails harmlessly after launch.
  /usr/bin/zsh -c '
    cd -- "$1" || exit 1
    if [ -x /usr/local/bin/agent-session-sync ]; then
      /usr/local/bin/agent-session-sync --check-claude-rc "$PWD" || exit 0
      export TCLAUDE_RC_GATE=/usr/local/bin/agent-session-sync
    fi
    source /usr/local/lib/fcvm/t-claude.zsh || exit 1
    printf "fcvm-claude: starting remote control in %s\n" "$PWD"
    t-claude --auto --remote-control
  ' fcvm-claude "$repo" || true

  key="$(printf '%s' "$repo" | cksum | awk '{print $1}')_$(printf '' | cksum | awk '{print $1}')"
  live=0
  for _attempt in $(seq 1 20); do
    window=$(tmux list-windows -a -F '#{window_id} #{@tclaude_key}' 2>/dev/null \
      | awk -v key="$key" '$2 == key {print $1; exit}')
    if [ -n "$window" ]; then
      pane_pid=$(tmux display-message -p -t "$window" '#{pane_pid}' 2>/dev/null)
      child_args=$(ps -o args= --ppid "$pane_pid" 2>/dev/null)
      if printf '%s\n' "$child_args" | grep -Fq -- '--remote-control' \
        && printf '%s\n' "$child_args" | grep -Eq 'claude|nosync-wrap'; then
        live=1
        break
      fi
    fi
    sleep 0.25
  done

  if [ "$live" -eq 1 ]; then
    ready_count=$((ready_count + 1))
    echo "fcvm-claude: ready in $repo"
  else
    failed_count=$((failed_count + 1))
    echo "fcvm-claude: no live --remote-control process in $repo" >&2
  fi
done < "$REPOS"

printf 'ready=%s failed=%s at=%s\n' "$ready_count" "$failed_count" "$(date -Is)" \
  > "$STATE/last-start"
echo "fcvm-claude: ready=$ready_count failed=$failed_count"
LAUNCHER
chmod 755 /usr/local/bin/fcvm-claude-active-repos

cat > /etc/systemd/system/fcvm-claude-rc.service <<'UNIT'
[Unit]
Description=Claude Code remote control for active FCVM repositories
# After dev-selfupdate: at boot it may install a new launcher and a new agent-active-dirs.
# Without this ordering the two ran side by side, and on 2026-11-26 the launcher read the
# old picker's folder list two minutes before the new one was installed, reopening 32 idle
# sessions the new picker leaves out. A no-change self-update takes seconds; an apply, minutes.
After=network-online.target dev-selfupdate.service
Wants=network-online.target

[Service]
Type=oneshot
RemainAfterExit=yes
User=ubuntu
Environment=HOME=/home/ubuntu
Environment=TERM=xterm-256color
Environment=PATH=/home/ubuntu/.local/bin:/home/ubuntu/.npm-global/bin:/usr/local/bin:/usr/bin:/bin
WorkingDirectory=/home/ubuntu
# Integrity, not identity. This used to be a sha256 of one revision, left behind when the
# installer above dropped its pin to track main. The two then disagreed by construction:
# every upstream t-claude commit changed the file, the hash stopped matching, ExecCondition
# returned non-zero, and systemd SKIPPED the unit -- silently, because a skip is the
# correct, quiet behaviour for a condition that says "nothing to do". The ARM box booted
# with no Claude session twice before anyone asked why, and it would have recurred on every
# t-claude commit forever.
#
# zsh -n is the same check the installer uses to decide the download is sound, so the guard
# now asks the question that actually matters -- is this file valid t-claude -- rather than
# is it one specific historical copy.
ExecCondition=/bin/sh -c 'zsh -n /usr/local/lib/fcvm/t-claude.zsh >/dev/null 2>&1'
ExecCondition=/bin/sh -c 'command -v claude >/dev/null 2>&1 && claude auth status >/dev/null 2>&1'
ExecStart=/usr/local/bin/fcvm-claude-active-repos
TimeoutStartSec=300

# Every repository uses ubuntu's tmux server (now in ubuntu's private socket directory
# under /home/ubuntu, like every other user's). Keep all boot-launched sessions in
# one cgroup; separate per-repo units would let one unit kill the shared server.
# OOMPolicy=continue: if the kernel OOM-kills a runaway build/test child inside one pane,
# systemd's default OOMPolicy=stop would kill the entire cgroup -- wiping ubuntu's tmux
# server and every other Claude session (hit 2026-12-24 after a 215-node-worker burst).
KillMode=control-group
OOMPolicy=continue

[Install]
WantedBy=multi-user.target
UNIT

systemctl daemon-reload
# Enable even before the personal Claude login exists. ExecCondition skips cleanly while
# auth is absent/expired, and a later boot retries without another provisioning pass.
# --no-block: this script runs inside dev-selfupdate's start job, which the unit is ordered
# after, so a blocking start would wait on itself until dev-selfupdate timed out.
systemctl enable fcvm-claude-rc.service >/dev/null 2>&1 || true
systemctl start --no-block fcvm-claude-rc.service >/dev/null 2>&1 || true

# Nothing automatic restarts this box's sessions. After unattended-upgrades updates a library,
# needrestart restarts every service that still maps the old copy. This unit holds ubuntu's
# tmux server, so restarting it kills every session in it: on 2026-10-07 a libfreetype6
# security update did exactly that. needrestart now lists the unit as deferred instead. The
# same goes for unattended-upgrades' 03:00 reboot (dev-instance-common.tf), which stays on for
# the on-demand boxes. The metal boxes are spot: they stop and start on their own terms (see
# auto-reboot.tf), and that start loads the new library and kernel.
${local.metal_update_guards}
# ------------------------------------------------------------- new repos within seconds
# The launcher above looks once, at boot. This watches every 5 seconds and starts a session (and a
# Codex thread) for a repository that appears later. See agent-session-sync.tf.
${local.agent_session_sync_enable_ubuntu}

# ------------------------------------------------------------- Codex thread per window
# Every folder that got a tmux window above also gets a Codex thread, so it shows up in the
# Codex app. Runs after the launcher (which writes the list) and the Codex daemon; a folder
# that already has a thread is only checked, so after the first boot this is quick.
${local.codex_seed_thread_install}
cat > /etc/systemd/system/fcvm-codex-seed.service <<'UNIT'
[Unit]
Description=Seed a Codex thread for every repository fcvm-claude-rc opened a window for
After=fcvm-claude-rc.service codex-rc@ubuntu.service network-online.target
Wants=network-online.target

[Service]
Type=oneshot
RemainAfterExit=yes
User=ubuntu
Environment=HOME=/home/ubuntu
WorkingDirectory=/home/ubuntu
ExecCondition=/bin/sh -c 'test -s /home/ubuntu/.local/state/fcvm-claude/repos && /home/ubuntu/.local/bin/codex login status >/dev/null 2>&1'
ExecStart=/usr/local/bin/codex-seed-thread --from /home/ubuntu/.local/state/fcvm-claude/repos
# A new folder costs one short model turn; the first boot after this lands may seed several.
TimeoutStartSec=1800

[Install]
WantedBy=multi-user.target
UNIT
# Retry until it succeeds. A boot while Codex is logged out (or before first login) SKIPS the
# unit, and nothing else would run it again until the next reboot. The timer re-runs it 15
# minutes after it last went inactive; once it succeeds, RemainAfterExit keeps it active, so the
# timer stops firing and the seed runs once per boot.
cat > /etc/systemd/system/fcvm-codex-seed.timer <<'TIMER'
[Unit]
Description=Retry Codex thread seeding until it succeeds (e.g. after `codex login`)

[Timer]
OnBootSec=15min
OnUnitInactiveSec=15min

[Install]
WantedBy=timers.target
TIMER
systemctl daemon-reload
systemctl enable fcvm-codex-seed.service >/dev/null 2>&1 || true
systemctl enable --now fcvm-codex-seed.timer >/dev/null 2>&1 || true
# --no-block: this setup often runs inside dev-selfupdate at boot, and the seed waits on the
# launcher and on model turns.
systemctl start --no-block fcvm-codex-seed.service >/dev/null 2>&1 || true
  SETUP
}

# The two update guards above, as one snippet: the boot script writes them, and so does a daily SSM association, because
# a box that has not booted since a guard was added never ran it. fcvm-metal-arm last booted 2026-10-06, the guards
# arrived 2026-10-07 (#294), and on 2026-10-11 an apt install's needrestart restarted fcvm-claude-rc and killed every
# session in ubuntu's tmux server. Writing a file is all it does: nothing is restarted.
locals {
  metal_update_guards = <<GUARDS
install -d -m 755 /etc/needrestart/conf.d
cat > /etc/needrestart/conf.d/fcvm-claude-rc.conf <<'NEEDRESTART'
# fcvm-claude-rc holds ubuntu's tmux server: list it as deferred, never restart it.
$nrconf{override_rc}{qr(^fcvm-claude-rc\.service$)} = 0;
NEEDRESTART
cat > /etc/apt/apt.conf.d/52unattended-upgrades-no-reboot <<'NOREBOOT'
// Read after 50unattended-upgrades: this spot box is not rebooted automatically.
Unattended-Upgrade::Automatic-Reboot "false";
NOREBOOT
GUARDS

  metal_update_guard_instances = concat(
    var.enable_firecracker_instance ? [aws_instance.firecracker_dev[0].id] : [],
    var.enable_x86_dev_instance ? [aws_instance.x86_dev[0].id] : [],
  )
}

resource "aws_ssm_association" "metal_update_guards" {
  count = length(local.metal_update_guard_instances) > 0 ? 1 : 0

  name                = "AWS-RunShellScript"
  association_name    = "metal-update-guards"
  schedule_expression = "rate(1 day)"
  max_concurrency     = "2"
  max_errors          = "1"

  targets {
    key    = "InstanceIds"
    values = local.metal_update_guard_instances
  }

  parameters = {
    commands         = "set -eu\n${local.metal_update_guards}echo 'metal update guards written'"
    executionTimeout = "60"
  }
}
