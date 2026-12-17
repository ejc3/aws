# jumpbox2-user-data.tf
#
# Full boot-time bootstrap for both admin boxes: jumpbox-2 (jumpbox2.tf) and the original
# jumpbox (jumpbox.tf). Everything an admin box needs comes from `terraform apply` alone:
# shell, tmux + Eternal Terminal, AWS CLI, terraform itself, git/gh authenticated as ejc3,
# Claude Code and Codex with remote control, and the fcvm-ec2 key needed to reach the rest of
# the fleet. Published as user-data/jumpbox2.sh and user-data/jumpbox.sh. Each instance's
# bootstrap fetches its copy at first boot; a running box converges by re-fetching and
# re-running it.
#
# Every step checks before it acts, so a re-run on a configured box only changes what it
# owns: Eternal Terminal is moved to the pinned version (and restarted) only when it runs
# another, an existing gh login is left alone, and an existing fcvm-ec2 key is never overwritten.
#
# Runs as root (cloud-init's default), matching every other box's user_data convention --
# per-user steps drop privileges explicitly with `sudo -u ubuntu`.

locals {
  # The Eternal Terminal build every box installs: ejc3/EternalTerminal's binaries-7.x release, rebuilt from upstream
  # et-v<version> by its build-binaries workflow. The admin boxes and the nextjs-ct containers install it by these
  # checksums; the metal boxes' weekly et-update takes the release as published and builds this version from source
  # only as a fallback. The release is replaced in place on each rebuild, so a rebuild changes these checksums.
  et_release = {
    version = "7.1.1"
    sha256 = {
      aarch64 = "1a76d20fe13358d2c5b667be3d28868b2067b617dfcd7af963171c6c0c14541c"
      x86_64  = "14179dde8c8ecd28e2c080aca6ff53b52b7d69b8d66676d9935b1d1d4d62c1fd"
    }
  }
  jumpbox_2_user_data = <<-SCRIPT
#!/bin/bash
set -uxo pipefail
export DEBIAN_FRONTEND=noninteractive

${local.linux_ip_options_bootstrap}

# ---------------------------------------------------------------- base packages
apt-get update -y || true
apt-get install -y curl git build-essential zsh jq unzip tar || echo "WARNING: some base packages failed"

# ---------------------------------------------------------------- swap
# t4g.micro is 1GB RAM. terraform alone can use several hundred MB planning against this
# repo's ~155 resources; that has to coexist with the AWS CLI, git, and potentially an
# agent, all at once. A 2GB swapfile turns a would-be OOM kill into a slow moment, the
# same reasoning used on nextjs-dev.
if ! swapon --show=NAME --noheadings | grep -q .; then
  fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile >/dev/null && swapon /swapfile
  grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

# ---------------------------------------------------------------- aws cli v2
# No awscli apt package on Ubuntu 24.04 -- the official installer is the only reliable
# route (observed repeatedly across every box in this repo).
if ! command -v aws >/dev/null 2>&1; then
  curl -fsSL "https://awscli.amazonaws.com/awscli-exe-linux-$(uname -m).zip" -o /tmp/awscliv2.zip
  (cd /tmp && unzip -qo awscliv2.zip && ./aws/install && rm -rf /tmp/aws /tmp/awscliv2.zip)
fi

# ---------------------------------------------------------------- terraform
# Pinned to the version the original jumpbox actually runs day to day (`terraform
# version` there reports 1.10.3), so the two admin boxes behave identically against the
# same state rather than drifting on a provider-behavior edge case between versions.
TF_VERSION="1.10.3"
if ! command -v terraform >/dev/null 2>&1 || ! terraform version 2>/dev/null | head -1 | grep -q "$TF_VERSION"; then
  TARCH=$(dpkg --print-architecture)
  curl -fsSL "https://releases.hashicorp.com/terraform/$TF_VERSION/terraform_$${TF_VERSION}_linux_$${TARCH}.zip" -o /tmp/tf.zip \
    && unzip -qo /tmp/tf.zip -d /tmp \
    && install -m 755 /tmp/terraform /usr/local/bin/terraform \
    && rm -f /tmp/tf.zip /tmp/terraform \
    || echo "WARNING: terraform install failed"
fi

# ---------------------------------------------------------------- tmux (prebuilt, not compiled)
# The metal boxes' et_setup/tmux compile from source, which is fine on 64 vCPU and wrong
# here -- this is the same prebuilt-binary approach already proven on nextjs-dev.
if ! command -v tmux >/dev/null 2>&1 || ! /usr/local/bin/tmux -V 2>/dev/null | grep -q "3\.[6-9]"; then
  TARCH=$(uname -m)
  if curl -fsSL --retry 3 "https://github.com/ejc3/tmux/releases/download/binaries-3.x/tmux-$TARCH.tar.gz" -o /tmp/tmux.tgz && [ -s /tmp/tmux.tgz ]; then
    tar xzf /tmp/tmux.tgz -C /tmp && install -m 755 /tmp/tmux /usr/local/bin/tmux && rm -f /tmp/tmux.tgz /tmp/tmux
  else
    apt-get install -y tmux || true
  fi
fi

# ---------------------------------------------------------------- eternal terminal (pinned 7.x build)
# The build pinned in local.et_release (ejc3/EternalTerminal binaries-7.x, checked by sha256). A box running another
# version (the original jumpbox ran 6.2.11 from /usr/local/bin) gets the pinned one in /usr/bin, the old binaries move
# to /usr/local/lib/et-previous (so PATH, which puts /usr/local/bin first, finds the new etterminal), and etserver is
# restarted, which drops live ET connections once (tmux sessions survive; reconnect). A box already on it is untouched.
ET_WANT="${local.et_release.version}"
case "$(uname -m)" in
  aarch64) ET_SHA="${local.et_release.sha256.aarch64}" ;;
  x86_64) ET_SHA="${local.et_release.sha256.x86_64}" ;;
  *) ET_SHA="" ;;
esac
ET_CHANGED=0
# Check OUTPUT, not exit status: some builds print their version then exit non-zero.
if ! /usr/bin/etserver --version 2>&1 </dev/null | grep -qF "$ET_WANT" && [ -n "$ET_SHA" ]; then
  apt-get install -y libprotobuf32t64 libsodium23 >/dev/null 2>&1 || \
    apt-get install -y libprotobuf32t64 >/dev/null 2>&1 || \
    echo "WARNING: could not install ET runtime deps"
  ET_TMP=$(mktemp -d)
  if curl -fsSL --retry 3 "https://github.com/ejc3/EternalTerminal/releases/download/binaries-7.x/et-$(uname -m).tar.gz" -o "$ET_TMP/et.tgz" \
    && echo "$ET_SHA  $ET_TMP/et.tgz" | sha256sum -c --quiet - \
    && tar xzf "$ET_TMP/et.tgz" -C "$ET_TMP" && chmod +x "$ET_TMP/et" "$ET_TMP/etserver" "$ET_TMP/etterminal" \
    && "$ET_TMP/etserver" --version 2>&1 </dev/null | grep -qF "$ET_WANT"; then
    install -m 755 "$ET_TMP/et" "$ET_TMP/etserver" "$ET_TMP/etterminal" /usr/bin/
    for b in et etserver etterminal; do
      if [ -e "/usr/local/bin/$b" ]; then mkdir -p /usr/local/lib/et-previous && mv -f "/usr/local/bin/$b" /usr/local/lib/et-previous/; fi
    done
    ET_CHANGED=1
  else
    echo "WARNING: Eternal Terminal $ET_WANT not installed (download, checksum or version check failed); keeping the current one"
  fi
  rm -rf "$ET_TMP"
fi
ET_BIN=""
for candidate in /usr/bin/etserver /usr/local/bin/etserver; do
  if [ -x "$candidate" ] && "$candidate" --version 2>&1 </dev/null | grep -qE '[0-9]+\.[0-9]+'; then
    ET_BIN="$candidate"
    break
  fi
done
if [ -n "$ET_BIN" ]; then
  # `enable --now` only starts an etserver that is not active; a changed unit takes effect at the next restart.
  cat > /etc/systemd/system/etserver.service <<UNIT
[Unit]
Description=Eternal Terminal Server
After=network.target

[Service]
Type=simple
ExecStart=$ET_BIN --port 2022
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
UNIT
  systemctl daemon-reload
  systemctl enable --now etserver.service 2>/dev/null || true
  # Restarted only when a new version was just installed above.
  if [ "$ET_CHANGED" = 1 ]; then systemctl restart etserver.service || true; fi
fi

# ---------------------------------------------------------------- shell env (ubuntu only)
# zsh, starship, atuin, fzf, t-claude/nosync-wrap, hollowed tmux.conf -- the SAME body
# every other box runs, so there is one definition of "our shell" and nothing to keep in
# sync by hand across five boxes.
sudo -u ubuntu bash << 'USERSHELL' || echo "WARNING: shell env setup had errors"
${local.user_shell_env}
USERSHELL
chsh -s /usr/bin/zsh ubuntu 2>/dev/null || true

# ---------------------------------------------------------------- github cli + auth
if ! command -v gh >/dev/null 2>&1; then
  curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
    | dd of=/usr/share/keyrings/githubcli-archive-keyring.gpg
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
    > /etc/apt/sources.list.d/github-cli.list
  apt-get update || true
  apt-get install -y gh || echo "WARNING: gh install failed"
fi
${local.gh_auth_script}

# ---------------------------------------------------------------- this repo
# Cloned authenticated as ubuntu via the credential helper gh_auth_script just configured,
# so it is immediately usable for `terraform plan`/`apply` without a manual clone step.
if [ ! -d /home/ubuntu/aws ]; then
  sudo -u ubuntu git clone https://github.com/ejc3/aws.git /home/ubuntu/aws \
    || echo "WARNING: could not clone ejc3/aws"
fi

# ---------------------------------------------------------------- node.js (general CLI tooling)
# Keep the existing tooling runtime; native Claude below does not depend on npm.
if ! command -v node >/dev/null 2>&1; then
  curl -fsSL https://deb.nodesource.com/setup_22.x | bash -
  apt-get install -y nodejs
fi

# ---------------------------------------------------------------- claude code
# Match the dev hosts: one user-owned native install that can update without sudo.
# Never use `command -v claude` as the native guard: a stale /usr/bin npm copy satisfies
# it. This only installs the program; personal login and history remain untouched.
sudo -u ubuntu -H bash -c 'set -o pipefail; [ -x "$HOME/.local/bin/claude" ] || curl -fsSL https://claude.ai/install.sh | bash' >/dev/null 2>&1 \
  || echo "WARNING: claude native install failed"

# Ensure interactive shells prefer the same native binary as remote-control sessions.
sudo -u ubuntu -H bash -c 'grep -q "HOME/.local/bin" ~/.zshrc 2>/dev/null || printf "%s\\n" "export PATH=\"\$HOME/.local/bin:\$PATH\"" >> ~/.zshrc'

# Remove the obsolete global copy only after the native binary actually runs as ubuntu.
# Do not run npm lifecycle scripts, alter personal credentials, or restart any sessions.
if sudo -u ubuntu -H /home/ubuntu/.local/bin/claude --version >/dev/null 2>&1; then
  npm uninstall -g --ignore-scripts @anthropic-ai/claude-code >/dev/null 2>&1 \
    || echo "WARNING: legacy npm claude removal failed"
else
  echo "WARNING: native claude unavailable -- keeping the npm copy"
fi

# ---------------------------------------------------------------- codex, with remote control
# Same setup as the metal boxes and nextjs-dev: standalone install, config.toml, and the
# codex-rc@ systemd unit. The unit only ENABLES once ~/.codex/auth.json exists -- `codex
# login --device-auth` is the other manual step, same reason as claude above. The admin
# role gives Codex sessions jumpbox guidance, not the dev-box sandbox guidance.
FLEET_HOST_ROLE=admin
${local.codex_remote_control}

# ---------------------------------------------------------------- new repos within seconds
# A cheap 5-second watch (agent-session-sync.tf): a repository marked for interactive use gets a Claude
# session and a Codex thread without a reboot. Both admin jumpboxes require the marker before starting
# either agent; an allowed repository origin does not approve its startup hooks. It runs as ubuntu,
# starts nothing when there is no tmux server, and downloads nothing: the script is this file's own copy.
${local.codex_seed_thread_install}
${local.agent_session_sync_prepare_admin}
${local.agent_session_sync_install}
${local.agent_session_sync_enable_admin}

# ---------------------------------------------------------------- user-level agent instructions
# A starter ~/.codex/AGENTS.md with ~/.claude/CLAUDE.md linked to it, only when ubuntu has
# neither (user-agents.tf). The files are this script's own copy; nothing is downloaded.
${local.user_agents_seed_ubuntu}

# ---------------------------------------------------------------- fcvm-ec2 key
# The key every box in this fleet trusts for inbound SSH, restored from the Secrets
# Manager backup (fcvm-ec2-key-backup.tf) so this box can reach the rest of the fleet
# exactly the way the original jumpbox does. NOT the dev-hop key: that key is deliberately
# absent from every jumpbox by design (dev-hop-key.tf) -- dev servers reach each other
# with it, but no jumpbox holds it, and that must stay true for both admin boxes.
# An existing key is never replaced. xtrace is off while the private key is in memory, and
# the caller's tracing is restored afterwards rather than forced on, as dev-hop-key.tf does:
# a caller running without -x must not start tracing everything after this block.
FCVM_KEY_FILE=/home/ubuntu/.ssh/fcvm-ec2
if [ -s "$FCVM_KEY_FILE" ]; then
  echo "fcvm-ec2 key already present -- leaving it alone"
else
  case $- in *x*) FCVM_XTRACE=1 ;; *) FCVM_XTRACE="" ;; esac
  set +x
  FCVM_KEY=$(aws secretsmanager get-secret-value --secret-id fcvm-ec2-ssh-key \
    --region us-west-1 --query SecretString --output text 2>/dev/null)
  if [ -n "$FCVM_KEY" ]; then
    install -d -m 700 -o ubuntu -g ubuntu /home/ubuntu/.ssh
    printf '%s\n' "$FCVM_KEY" > "$FCVM_KEY_FILE"
    chmod 600 "$FCVM_KEY_FILE"
    chown ubuntu:ubuntu "$FCVM_KEY_FILE"
    echo "fcvm-ec2 key restored"
  else
    echo "WARNING: fcvm-ec2-ssh-key secret is empty or unreadable -- this box cannot reach the rest of the fleet until it is populated (see fcvm-ec2-key-backup.tf)"
  fi
  unset FCVM_KEY
  if [ -n "$FCVM_XTRACE" ]; then set -x; fi
  unset FCVM_XTRACE
fi

echo "admin box ready"
SCRIPT
}

resource "aws_s3_object" "jumpbox_2_user_data" {
  count        = var.enable_jumpbox_2 ? 1 : 0
  bucket       = aws_s3_bucket.dev_scripts.id
  key          = "user-data/jumpbox2.sh"
  content      = local.jumpbox_2_user_data
  content_type = "text/x-shellscript"
  tags         = { Name = "jumpbox-2-user-data" }
}

# The same script for the original jumpbox, fetched by its bootstrap (jumpbox.tf).
resource "aws_s3_object" "jumpbox_user_data" {
  count        = var.enable_jumpbox ? 1 : 0
  bucket       = aws_s3_bucket.dev_scripts.id
  key          = "user-data/jumpbox.sh"
  content      = local.jumpbox_2_user_data
  content_type = "text/x-shellscript"
  tags         = { Name = "jumpbox-user-data" }
}
