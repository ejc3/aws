# nextjs-user-data.tf
#
# Setup script for the Next.js dev box, published to S3 and fetched at boot (same
# pattern as the other dev boxes, so it can be updated without recreating the instance).
#
# Three things it sets up:
#   1. Separate Unix users (colton, connor, colin, ejc3, skevh, dave) so each has their own home, their own
#      `gh auth login`, and their own projects. Nobody shares a GitHub identity.
#   2. cloudflared, running as a system service, holding the tunnel to Cloudflare.
#   3. `ndev` -- run it in a Next.js project and it starts `next dev` on a deterministic
#      port, registers <$USER> or <$USER>-<slug>.<their zone> -> that port with the tunnel,
#      and prints the URL. Multiple worktree publishes stay up concurrently. Cloudflare
#      Access gates every hostname; which zone and which identity provider follows from the
#      account (cc-games/Google, dolphin-labs/GitHub).

locals {
  nextjs_tunnel_id = "60234535-279b-4b20-bbc3-7fd353abb7f6"
  nextjs_domain    = "cc-games.dev"

  # Second zone on the same box. Deliberately a SEPARATE tunnel from cc-games: a bad
  # ingress rewrite on one project must not take the other project's URLs down, and these
  # are different people's work.
  #
  # Read from the resource rather than pasted in, so that recreating the tunnel cannot
  # leave the box pointing at a UUID that no longer exists. Null when the zone is disabled.
  dolphin_tunnel_id = one(cloudflare_zero_trust_tunnel_cloudflared.dolphin_labs[*].id)
  dolphin_domain    = "dolphin-labs.dev"

  # Zone -> tunnel. dolphin drops out entirely when the zone is off, which is what makes
  # the "no zone" branch in ndev-zone reachable instead of theoretical.
  nextjs_zone_tunnel = merge(
    { (local.nextjs_domain) = local.nextjs_tunnel_id },
    local.dolphin_tunnel_id == null ? {} : { (local.dolphin_domain) = local.dolphin_tunnel_id },
  )

  # Which zone a user publishes to. Derived from the account rather than chosen at publish
  # time, so nobody can accidentally put a preview on the other project's domain -- and so
  # `ndev` stays a bare command with no flags to remember. Users whose zone is not currently
  # enabled are simply absent, and ndev refuses for them by name.
  nextjs_user_zone = {
    for u, z in {
      colton = local.nextjs_domain
      connor = local.nextjs_domain
      colin  = local.nextjs_domain
      ejc3   = local.dolphin_domain
      skevh  = local.dolphin_domain
      dave   = local.dolphin_domain
    } : u => z if contains(keys(local.nextjs_zone_tunnel), z)
  }

  # Cross-zone and dedicated service routes published by the container host as well as the legacy setup.
  # Only this reviewed list can map an account's service onto an exact hostname.
  nextjs_pinned_routes = {
    for u, spec in local.opencode_web_users : spec.hostname => {
      zone = local.nextjs_domain, port = spec.proxy_port, user = u, dir = "/home/${u}"
    }
  }
  nextjs_pinned_rows = join("\n", [
    for h, r in local.nextjs_pinned_routes :
    "pin_route ${r.zone} ${h} ${r.port} ${r.user} ${r.dir}" if contains(keys(local.nextjs_zone_tunnel), r.zone)
  ])

  # The case arms below are built as data rather than with %{ for } directives inside the
  # heredoc: the directive form trims the newlines between arms and emits the whole case
  # statement on one line. Valid shell, but unreadable when debugging on the box.
  nextjs_zone_arms = join("\n", [for z, t in local.nextjs_zone_tunnel : "      ${z}) echo \"${t}\" ;;"])
  nextjs_user_arms = join("\n", [for u, z in local.nextjs_user_zone : "      ${u}) echo \"${z}\" ;;"])

  # Same reason as the case arms: these emit whole STATEMENTS, and the directive form ran
  # them together into "systemctl daemon-reloadsystemctl enable ..." -- a syntax error
  # rather than merely ugly, because statements need a separator and case arms do not.
  nextjs_zone_rebuild = join("\n", [
    for z, t in local.nextjs_zone_tunnel :
    "CHANGED=0\n/usr/local/bin/ndev-rebuild ${z} || CHANGED=$?\nif [ \"$CHANGED\" = \"10\" ]; then\n  systemctl restart \"cloudflared@${z}\"\nelse\n  systemctl is-active --quiet \"cloudflared@${z}\" || systemctl start \"cloudflared@${z}\"\nfi\ntrue"
  ])
  # Enable for boot, and START only if it is down. An unchanged setup must not restart
  # either tunnel. cloudflared cannot reload local ingress on SIGHUP; only a changed
  # zone is restarted by nextjs_zone_rebuild, briefly interrupting that zone's connections.
  nextjs_zone_enable = join("\n", [
    for z, t in local.nextjs_zone_tunnel :
    "systemctl enable \"cloudflared@${z}\" >/dev/null 2>&1 || true\nsystemctl is-active --quiet \"cloudflared@${z}\" || systemctl start \"cloudflared@${z}\" || echo \"WARNING: cloudflared@${z} did not start\""
  ])

  # Unix accounts. People may also add their own keys to ~/.ssh/authorized_keys.
  # `ej` was replaced by `ejc3`, matching the GitHub login so the account name, the git
  # identity and the repos all read the same. Created FRESH rather than renamed: the old
  # home held only tooling (zsh/atuin/fzf) with no credentials and no repos, and building
  # it from nothing exercises the same path a new person takes -- which is the point, since
  # `skevh` is arriving the same way. A rename would have preserved 363MB and proven
  # nothing. This list only decides which accounts must EXIST; removing a name from it does
  # not delete the account.
  nextjs_users = ["colton", "connor", "colin", "ejc3", "skevh", "dave"]
  # Accounts whose boot-launched folders also get a Codex thread (codex-seed@<user>), so each
  # folder shows up in their Codex app. Deliberately not everyone: skevh is left out.
  nextjs_codex_seed_users = ["colton", "connor", "colin", "ejc3"]
  # Accounts whose Claude Code folders also get OpenCode sessions (opencode-seed@<user>), so every
  # active repository/worktree from agents-start appears in their OpenCode web UI (owner, 2026-12-30).
  nextjs_opencode_seed_users = ["colton", "connor", "ejc3"]

  # The owner uses the instance key pair from the phone to reach these three accounts.
  # Member entries disable forwarding of the owner’s local SSH agent.
  nextjs_owner_phone_ssh_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAINwtXjjTCVgT9OR3qrnz3zDkV2GveuCBlWFXSOBG2joe fcvm-ec2"

  # Declare each account's keys so a rebuild preserves access. People may also
  # keep their own keys in their home directories.
  # Public keys only; nothing secret lives in this file.
  # A LIST per user, not a single string. ejc3 legitimately carries several keys (a personal
  # one plus service keys like the instinct bot), and the old map(string) could hold exactly
  # one -- so every additional key had to be installed by hand, which meant terraform did not
  # know about it and a rebuild would silently drop it.
  nextjs_user_keys = {
    colton = [
      "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMkDiSjc5h8pkS6huofWCwpFwa0kY6UaWUH2JYkT7K6i colton",
      "no-agent-forwarding ${local.nextjs_owner_phone_ssh_key}",
    ]
    connor = [
      "no-agent-forwarding ${local.nextjs_owner_phone_ssh_key}",
    ]
    colin = [
      "no-agent-forwarding ${local.nextjs_owner_phone_ssh_key}",
    ]
    skevh = [
      "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEdvVbYeu8+3tHPYk/A/67qa5yoTaagVSaW+iQQncUVA stevekrutzler@Steves-iMac.local",
      # Odo, Steve's Muse agent. Installed by hand on skevh on 2026-09-15 and declared here
      # on 2026-09-16 so a rebuild keeps it. Its comment "hatch" is also on one of ejc3's
      # keys, so identify this one by fingerprint SHA256:JjkaJiaQsOmP6it1Ur0N4AfKb3Ujlu3oSH1F64xRP8U.
      "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAICdxS/iqNTTCvqMdm3uozUZund8S4d8H7/hLCCY+Oy7q hatch",
    ]
    dave = [
      "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIDiMctmXSeeNTI0jbt2bryS23fls0ENgF9vOZOY2nqnt maps-project@garage-wsl",
    ]
    # All of ejc3's keys, including two that were installed by hand and existed only on
    # the running instance -- invisible to terraform and silently lost on any rebuild.
    # Adopted 2026-09-11 by reading them off the box; declaring them is what makes them
    # survive. If a key here is no longer wanted, move it to nextjs_retired_user_keys
    # rather than deleting the line, or the append-only installer leaves it authorized.
    ejc3 = [
      # The owner's Mac Touch ID key for direct SSH to this personal account.
      "sk-ecdsa-sha2-nistp256@openssh.com AAAAInNrLWVjZHNhLXNoYTItbmlzdHAyNTZAb3BlbnNzaC5jb20AAAAIbmlzdHAyNTYAAABBBEkvZoiNFWwF1jGRNq8a7OtoeF8HlZRJfDLO+RmYXIH+l4bdU8H1kJtfC8fHX/IcCl4CLOikim/HxTOuEiQcEdkAAAAEc3NoOg== owner-mac-touchid",
      # The fleet hop key, so `ssh dolphin` from the metal boxes lands in ejc3's account where
      # the dolphin-labs checkout lives. Not an escalation: the same key already reaches ubuntu
      # on this box, and ubuntu has passwordless sudo here. Dev boxes still hold no key that
      # reaches a jumpbox.
      trimspace(tls_private_key.dev_hop.public_key_openssh),
      "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIPSxIJ95P2xn4qJpFoGlRMpzstp5RTbj5KJAh2JH5UVi dolphin-labs-instinct-2026-09-11",
      "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGZTP2GqL7R1kFzSqoI6QLo3j/VacE9MK+tuXmHLCAFn hatch",
      "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAILzudSh+XRY5YsnNnAWDTjKXNeZUueYq/etoVXsTrpx4 grok-bot-box-ejc3",
      # For dolphin access, declared 2026-09-17 at the owner's request. Generated off the box,
      # so unlike the keys above this is a new grant rather than an adoption of something the
      # instance already authorized: SHA256:tsfGYA0b848cRjsAWRAIG59lR7593BA06LaSncfyQOA.
      "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIM3U+Or6AG9kj/94JubpeKkNz7Jo872Piljcom/Gyj2P dolphin",
      local.nextjs_owner_phone_ssh_key,
    ]
  }

  # Flattened to "user|key" lines so the script can be fed ONE interpolation instead of a
  # nested terraform for-directive. The ~ trim markers on those directives strip the newline
  # on both sides and weld generated statements onto the previous line; that has already
  # broken this file once.
  nextjs_user_key_lines = flatten([
    for ku, keys in local.nextjs_user_keys : [for kk in keys : "${ku}|${kk}"]
  ])

  # Keys that were here and are NOT any more. The block below only ever APPENDS to
  # authorized_keys (grep -qxF || echo >>), which is right -- it must never clobber a key
  # someone added by hand -- but it means editing nextjs_user_keys adds the new key and
  # leaves the old one authorized forever. Anything retired therefore has to be named here
  # so it can be removed explicitly.
  #
  # Empty: the one key that was here (generated for Steve with a passphrase that was then lost, so nobody could use it,
  # retired 2026-08-17) is gone from every account on the box, so its entry was dropped. A key retired from now on is
  # listed here as its exact authorized_keys line.
  nextjs_retired_user_keys = []

  # Repositories to lay down for a user on first setup, so the box is useful the moment
  # they log in instead of starting at an empty home directory. Cloned only when that
  # user's own `gh` is authenticated -- these are private repos, and cloning them with
  # anyone else's credentials would either fail or, worse, leave a token behind.
  # dolphin-aws is the Dolphin account's Terraform, applied from this box only (dolphin-bootstrap.tf).
  nextjs_user_repos = {
    skevh = ["dolphin-labs-hq/dolphin-labs", "dolphin-labs-hq/dolphin-aws"]
    ejc3  = ["dolphin-labs-hq/dolphin-labs", "dolphin-labs-hq/dolphin-aws"]
    dave  = ["dolphin-labs-hq/dolphin-maps"]
  }

  nextjs_user_data = <<-SCRIPT
#!/bin/bash
set -uxo pipefail

${local.linux_ip_options_bootstrap}

# ---------------------------------------------------------------- base packages
export DEBIAN_FRONTEND=noninteractive
apt-get update || true
# python3-venv is here because Ubuntu ships `venv` without `ensurepip`, so `python3 -m venv`
# fails on a stock image with an error that reads like a Python bug rather than a missing
# package. dolphin-labs' data pipeline is the first thing a new person runs, and it starts
# with exactly that command.
apt-get install -y curl git build-essential zsh jq unzip python3-venv || echo "WARNING: some packages failed"
# No awscli apt package on Ubuntu 24.04 -- use the official installer.
if ! command -v aws >/dev/null 2>&1; then
  curl -fsSL "https://awscli.amazonaws.com/awscli-exe-linux-$(uname -m).zip" -o /tmp/awscliv2.zip
  (cd /tmp && unzip -qo awscliv2.zip && ./aws/install && rm -rf /tmp/aws /tmp/awscliv2.zip)
fi

# Node 22 (Next.js needs a modern runtime)
if ! command -v node >/dev/null 2>&1; then
  curl -fsSL https://deb.nodesource.com/setup_22.x | bash -
  apt-get install -y nodejs
fi
npm install -g pnpm@12.15.0 >/dev/null 2>&1 || true

# ---------------------------------------------------------------- cloudflared
if ! command -v cloudflared >/dev/null 2>&1; then
  ARCH=$(dpkg --print-architecture)
  curl -fsSL -o /tmp/cloudflared.deb \
    "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-$${ARCH}.deb"
  dpkg -i /tmp/cloudflared.deb && rm -f /tmp/cloudflared.deb
fi

mkdir -p /etc/cloudflared
# Credentials come from Secrets Manager, never baked into this script or the AMI.
# One file per zone; the tunnel id is embedded so cloudflared can match them up.
aws secretsmanager get-secret-value --secret-id cloudflare-tunnel-credentials \
  --region us-west-1 --query SecretString --output text > /etc/cloudflared/creds-cc-games.dev.json
aws secretsmanager get-secret-value --secret-id cloudflare-dolphin-tunnel-credentials \
  --region us-west-1 --query SecretString --output text > /etc/cloudflared/creds-dolphin-labs.dev.json
chmod 600 /etc/cloudflared/creds-*.json

# The dolphin secret holds only the TunnelSecret; cloudflared also wants AccountTag and
# TunnelID in the same file. Fill them in rather than storing three copies of the same
# facts in Secrets Manager. Both come from the Terraform resource, so replacing the tunnel
# cannot leave the credentials naming one id while the ingress config names another.
python3 - <<'CREDFIX'
import json
p = "/etc/cloudflared/creds-dolphin-labs.dev.json"
d = json.load(open(p))
d.setdefault("AccountTag", "${var.cloudflare_account_id}")
d.setdefault("TunnelID", "${local.dolphin_tunnel_id}")
json.dump(d, open(p, "w"))
CREDFIX
chmod 600 /etc/cloudflared/creds-dolphin-labs.dev.json

# Keep the old path working for anything that still references it.
ln -sf /etc/cloudflared/creds-cc-games.dev.json /etc/cloudflared/credentials.json

# ------------------------------------------------------------- cloudwatch agent
# Memory is the constraint on this box and CloudWatch does not collect it by default. When
# the box fell over we had to INFER memory pressure from VolumeReadBytes, because no memory
# or swap metric existed. This publishes mem_used_percent and swap_used_percent so the
# leading indicator is visible instead of the consequence.
if ! systemctl is-active --quiet amazon-cloudwatch-agent 2>/dev/null; then
  CWA_ARCH=arm64
  case "$(uname -m)" in x86_64) CWA_ARCH=amd64 ;; esac
  CWA_TMP=$(mktemp /tmp/cwagent.XXXXXX.deb)
  if curl -fsSL --retry 3 \
    "https://amazoncloudwatch-agent.s3.amazonaws.com/ubuntu/$CWA_ARCH/latest/amazon-cloudwatch-agent.deb" \
    -o "$CWA_TMP" && [ -s "$CWA_TMP" ]; then
    dpkg -i "$CWA_TMP" >/dev/null 2>&1 || apt-get install -y -f >/dev/null 2>&1
    mkdir -p /opt/aws/amazon-cloudwatch-agent/etc
    cat > /opt/aws/amazon-cloudwatch-agent/etc/amazon-cloudwatch-agent.json <<'CWACONF'
{
  "agent": { "metrics_collection_interval": 60 },
  "metrics": {
    "namespace": "CWAgent",
    "append_dimensions": { "InstanceId": "$${aws:InstanceId}" },
    "aggregation_dimensions": [["InstanceId"]],
    "metrics_collected": {
      "mem": { "measurement": ["mem_used_percent", "mem_available"], "metrics_collection_interval": 60 },
      "swap": { "measurement": ["swap_used_percent"], "metrics_collection_interval": 60 }
    }
  }
}
CWACONF
    /opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl -a fetch-config -m ec2 \
      -c file:/opt/aws/amazon-cloudwatch-agent/etc/amazon-cloudwatch-agent.json -s >/dev/null 2>&1 \
      || echo "WARNING: cloudwatch agent installed but did not start"
  else
    echo "WARNING: could not download the cloudwatch agent; memory stays invisible"
  fi
  rm -f "$CWA_TMP"
fi

# ---------------------------------------------------------------------- ssm agent
# The out-of-band way in. sshd on this box once stopped completing its handshake under load,
# and there was no second channel: no way to read the load average, name the runaway, or
# even tell whether the machine was alive.
#
# The agent was NOT missing -- Ubuntu's AMI ships it as a SNAP, running as
# snap.amazon-ssm-agent.amazon-ssm-agent.service. Two things hid that:
#   * `systemctl is-active amazon-ssm-agent` reports inactive, because that unit name does
#     not exist on a snap install.
#   * installing the .deb does not "fix" it -- the package preinst refuses outright
#     ("installed in this instance by snap, please use snap") and exits 1.
# What was actually missing was AmazonSSMManagedInstanceCore on the instance role, so the
# agent ran for weeks and could never register. That is in nextjs-dev.tf.
if snap list amazon-ssm-agent >/dev/null 2>&1; then
  systemctl enable --now snap.amazon-ssm-agent.amazon-ssm-agent.service >/dev/null 2>&1 \
    || echo "WARNING: snap ssm agent present but would not start"
elif ! systemctl is-active --quiet amazon-ssm-agent 2>/dev/null; then
  SSM_ARCH=arm64
  case "$(uname -m)" in x86_64) SSM_ARCH=amd64 ;; esac
  SSM_TMP=$(mktemp /tmp/ssm-agent.XXXXXX.deb)
  if curl -fsSL --retry 3 \
    "https://s3.us-east-1.amazonaws.com/amazon-ssm-us-east-1/latest/debian_$SSM_ARCH/amazon-ssm-agent.deb" \
    -o "$SSM_TMP" && [ -s "$SSM_TMP" ]; then
    dpkg -i "$SSM_TMP" || apt-get install -y -f
    systemctl enable --now amazon-ssm-agent >/dev/null 2>&1 \
      || echo "WARNING: amazon-ssm-agent installed but did not start"
  else
    echo "WARNING: could not download amazon-ssm-agent; this host stays ssh-only"
  fi
  rm -f "$SSM_TMP"
fi

# ------------------------------------------------------------ setup self-update
# Terraform publishing this script to S3 does NOT reach a running box: the instance's
# user_data has ignore_changes, so it is read exactly once, at first boot. Every change
# therefore needed someone to SSH in and re-run it by hand -- and the times nobody did are
# how a stale copy once recreated a deleted account.
#
# This closes that gap, with three guards, because a script that runs unattended on the box
# that hosts everyone's work deserves them:
#   1. Only acts when the object's ETag actually changes, so it is a no-op almost always.
#   2. Refuses to run a script that fails `bash -n` -- a half-written publish cannot brick
#      the box, it just leaves the previous version in place and says so.
#   3. Checks the units that matter afterwards and logs loudly if any died, so a bad change
#      surfaces in `journalctl -u setup-sync` instead of as a mystery outage tomorrow.
#
# setup-sync's run log holds this whole script's output, so only root and adm may read it.
# An earlier setup-sync created it 0644, and this script usually runs inside that setup-sync
# with the file open, so tighten it now rather than at the next sync.
if [ -e /var/log/setup-sync.log ]; then
  chmod 0640 /var/log/setup-sync.log
  chgrp adm /var/log/setup-sync.log || echo "WARNING: could not give /var/log/setup-sync.log to group adm"
fi
# Written beside the target and renamed into place, never rewritten in place: this block
# runs INSIDE the setup-sync it replaces, and bash reads a running script from its byte
# offset, so an in-place rewrite makes the old setup-sync resume mid-line in the new text.
cat > /usr/local/bin/setup-sync.new <<'SETUPSYNC'
#!/bin/bash
set -uo pipefail
BUCKET=ejc3-dev-scripts
KEY=user-data/nextjs.sh
STATE=/var/lib/nextjs-setup
mkdir -p "$STATE"

ETAG=$(aws s3api head-object --bucket "$BUCKET" --key "$KEY" --region us-west-1          --query ETag --output text 2>/dev/null)
[ -n "$ETAG" ] || { echo "setup-sync: cannot reach s3://$BUCKET/$KEY"; exit 0; }
[ "$ETAG" = "$(cat "$STATE/applied-etag" 2>/dev/null)" ] && exit 0

echo "setup-sync: new script published (etag $ETAG), fetching"
NEXT=$(mktemp /tmp/nextjs-setup.XXXXXX.sh)
trap 'rm -f "$NEXT"' EXIT
aws s3 cp "s3://$BUCKET/$KEY" "$NEXT" --region us-west-1 >/dev/null 2>&1   || { echo "setup-sync: download failed, keeping current setup"; exit 0; }

if ! bash -n "$NEXT" 2>/tmp/setup-syntax.err; then
  echo "setup-sync: REFUSING to run -- published script has a syntax error:"
  sed 's/^/  /' /tmp/setup-syntax.err
  exit 0
fi

echo "setup-sync: running"
# The run log holds the whole setup's output, so only root and adm may read it. Set before
# the redirect below writes to it (a redirect keeps an existing file's mode), including on
# a file an earlier version left 0644.
[ -e /var/log/setup-sync.log ] || install -m 0640 -o root -g adm /dev/null /var/log/setup-sync.log
chmod 0640 /var/log/setup-sync.log
chgrp adm /var/log/setup-sync.log
bash "$NEXT" >/var/log/setup-sync.log 2>&1
RC=$?
echo "setup-sync: finished rc=$RC"
# 75 means setup stopped on purpose before finishing (it could not take the ndev lock).
# Other codes keep their old meaning: health below decides.
if [ "$RC" = 75 ]; then
  echo "setup-sync: setup stopped early; NOT recording this etag, so the next run retries"
  exit 1
fi

# A deleted checkout is not a failed unit: unpublish it before judging health, so one
# removed worktree cannot hold every future setup run in a retry loop.
[ ! -x /usr/local/bin/ndev-prune ] || /usr/local/bin/ndev-prune || echo "setup-sync: WARNING ndev-prune failed"

FAILED=""
for unit in cloudflared@cc-games.dev cloudflared@dolphin-labs.dev earlyoom; do
  systemctl is-active --quiet "$unit" || FAILED="$FAILED $unit"
done
# Primary labels plus any user-<slug> preview instances that are enabled.
for envf in /var/lib/ndev/instances/*.env /var/lib/ndev/*.env; do
  [ -f "$envf" ] || continue
  case "$envf" in
    */instances/*) label=$(basename "$envf" .env) ;;
    */registry*|*/registry.*) continue ;;
    *)
      base=$(basename "$envf" .env)
      # Skip non-user legacy files; only bare $user.env
      case " ${join(" ", local.nextjs_users)} " in
        *" $base "*) label=$base ;;
        *) continue ;;
      esac
      ;;
  esac
  systemctl is-enabled --quiet "ndev@$label" 2>/dev/null || continue
  systemctl is-active --quiet "ndev@$label" || FAILED="$FAILED ndev@$label"
done

if [ -n "$FAILED" ]; then
  echo "setup-sync: WARNING these units are not active after the run:$FAILED"
  echo "setup-sync: NOT recording this etag, so the next run retries"
  exit 1
fi

printf '%s' "$ETAG" > "$STATE/applied-etag"
echo "setup-sync: healthy, recorded etag"
SETUPSYNC
chmod 755 /usr/local/bin/setup-sync.new
mv -f /usr/local/bin/setup-sync.new /usr/local/bin/setup-sync

cat > /etc/systemd/system/setup-sync.service <<'SSSVC'
[Unit]
Description=Apply the published nextjs-dev setup script when it changes
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/bin/setup-sync
SSSVC

cat > /etc/systemd/system/setup-sync.timer <<'SSTIMER'
[Unit]
Description=Check for a newly published setup script

[Timer]
OnBootSec=5min
OnUnitActiveSec=10min

[Install]
WantedBy=timers.target
SSTIMER
systemctl daemon-reload
systemctl enable --now setup-sync.timer >/dev/null 2>&1 || true

# Record the running script's etag so the very first timer tick does not re-run the setup
# that is executing right now.
mkdir -p /var/lib/nextjs-setup
aws s3api head-object --bucket ejc3-dev-scripts --key user-data/nextjs.sh --region us-west-1   --query ETag --output text 2>/dev/null > /var/lib/nextjs-setup/applied-etag || true

# --------------------------------------------------- remote control: ensure it took
# Remote Control is bound to the CONVERSATION, not the process. Resuming one -- which an
# unattended launcher must do, or the user loses their work -- replays the RC session id
# recorded in that transcript. If the process that owned it is gone (a crash, an OOM, a
# restart) the reconnect fails and the session runs with no remote control at all. Retrying
# /remote-control cannot help: it only ever attempts the same doomed RECONNECT.
#
# The fix is what the TUI offers: disconnect the dead binding, then enable a fresh one --
# which keeps the conversation AND gets a working connection.
cat > /usr/local/bin/claude-rc-ensure <<'RCENSURE'
#!/bin/bash
# claude-rc-ensure <user> -- repair a DEAD Remote Control binding, and nothing else.
#
# THIS SCRIPT TYPES INTO A LIVE SESSION SOMEONE IS USING. Read the next paragraph before
# changing it.
#
# The first version triggered on the ABSENCE of a success string ("/rc active") in the
# pane. A Claude Code update changed that footer to render as just "/rc", so success became
# undetectable and the script "repaired" a perfectly healthy connection every time it ran
# -- 21 times in six hours per user. Each repair DISCONNECTED a working session, and the
# blind "1" keystroke meant for the enable menu landed in the prompt instead and was SENT
# AS A MESSAGE, so the kids' conversations filled with "1" / "Standing by." and burned
# tokens toward the usage limit. The repair's own side effect ("Remote Control
# disconnected.") then looked like the fault it was meant to fix, so it fed itself.
#
# Three rules keep that from recurring:
#   1. Trigger on an EXPLICIT failure string, never on the absence of a success string.
#      If upstream changes its wording again this does nothing, which is the safe way to
#      be wrong.
#   2. Never send a menu selection without first SEEING that menu on screen. Escape out
#      instead -- a stray keystroke in this TUI is a message, not a no-op.
#   3. Rate limit. A repair loop that can run every ten minutes must not be able to touch
#      the same session more than once an hour.
set -uo pipefail
WHO="$${1:?usage: claude-rc-ensure <user>}"
H="/home/$WHO"
U_UID=$(id -u "$WHO" 2>/dev/null || echo "")
TMUX_DIR="$H/.local/state/tmux"
if [ -n "$U_UID" ] && [ ! -S "$TMUX_DIR/tmux-$U_UID/default" ] && [ -S "/tmp/tmux-$U_UID/default" ] \
   && sudo -u "$WHO" -H env HOME="$H" TMUX_TMPDIR=/tmp tmux list-sessions >/dev/null 2>&1; then
  TMUX_DIR=/tmp
fi
tm() { sudo -u "$WHO" -H env HOME="$H" TMUX_TMPDIR="$TMUX_DIR" tmux "$@" 2>/dev/null; }
# EVERY window, not just the first (fixed 2026-09-25 by Claude): agents-start can launch more
# than one managed claude per user (~/.config/agent-extra-dirs), and the first-window-only
# version never looked at the others. Each window is judged on its own screen and rate-limited
# on its own, so a repair in one never blocks or triggers another.
pgrep -u "$WHO" -x claude >/dev/null 2>&1 || { echo "claude-rc-ensure: $WHO has no claude"; exit 0; }

# Only a window that IS a claude is ever judged, let alone typed into: t-claude must have keyed
# it (@tclaude_path) AND a claude process of this user must sit below its pane. Without this, a
# shell that merely PRINTS the reconnect error (a log tail, this script's own output) would
# match the failure string below and be sent "/remote-control" plus Enter as if it were a
# prompt. pane_current_command cannot answer this: t-claude runs claude under a python3
# wrapper, so a live claude pane reads "python3" (zsh -> python3 -> claude).
runs_claude() {
  local pid
  for pid in $(pgrep -u "$WHO" -x claude); do
    while [ -n "$pid" ] && [ "$pid" -gt 1 ]; do
      [ "$pid" = "$1" ] && return 0
      pid=$(ps -o ppid= -p "$pid" 2>/dev/null | tr -d ' ')
    done
  done
  return 1
}
# -a lists a window once per session that shows it (t-claude's grouped views share windows), so
# de-duplicate by line or one window would be judged -- and repaired -- several times.
wins=$(tm list-windows -a -F '#{window_id} #{pane_pid} #{@tclaude_path}' | sort -u \
  | while read -r wid panepid keyed; do
      [ -n "$keyed" ] && runs_claude "$panepid" && echo "$wid"
    done)
[ -n "$wins" ] || { echo "claude-rc-ensure: $WHO has no claude window"; exit 0; }

STATEDIR=/var/lib/claude-rc-ensure
mkdir -p "$STATEDIR"

repair_window() {
  local win="$1" label key STAMP now last P
  label=$(tm display-message -p -t "$win" '#{session_name}:#{window_name}')
  # Rate-limit key: the folder t-claude stamped on the window (stable across tmux restarts);
  # the window name, then its id, when it has none.
  key=$(tm display-message -p -t "$win" '#{@tclaude_path}')
  [ -n "$key" ] || key="$label"
  [ -n "$key" ] || key="$win"
  STAMP="$STATEDIR/$WHO-$(printf '%s' "$key" | cksum | awk '{print $1}')"

  # Only the CURRENT screen. Reading the whole scrollback means text left by an earlier
  # repair re-triggers the repair, forever.
  pane() { tm capture-pane -p -S -25 -t "$win"; }
  P="$(pane)"

  # The one fault this fixes: a stale binding on a resumed conversation, whose reconnect
  # cannot succeed no matter how many times /remote-control retries it. Note this is NOT the
  # same as the bare "Remote Control disconnected." line, which is also what a deliberate
  # disconnect prints -- matching that would make the script chase its own tail.
  case "$P" in
    *"Couldn't reconnect to your Remote Control session"*) ;;
    *) echo "claude-rc-ensure: $WHO $label nothing to repair"; return 0 ;;
  esac

  # An upstream 503 is not ours to fix; it recovers on its own and restarting costs the session.
  case "$P" in
    *"Session creation failed"*) echo "claude-rc-ensure: $WHO $label upstream 503, leaving alone"; return 0 ;;
  esac

  now=$(date +%s)
  last=$(cat "$STAMP" 2>/dev/null || echo 0)
  if [ $((now - last)) -lt 3600 ]; then
    echo "claude-rc-ensure: $WHO $label repaired within the last hour, backing off"
    return 0
  fi
  echo "$now" > "$STAMP"

  echo "claude-rc-ensure: $WHO $label reconnect is dead -- dropping the stale binding"
  tm send-keys -t "$win" '/remote-control' Enter; sleep 8
  case "$(pane)" in
    *"Disconnect this session"*)
      tm send-keys -t "$win" Up; tm send-keys -t "$win" Up; tm send-keys -t "$win" Enter; sleep 6
      ;;
    *)
      echo "claude-rc-ensure: $WHO $label disconnect menu never appeared; leaving the session alone" >&2
      tm send-keys -t "$win" Escape
      return 0
      ;;
  esac

  tm send-keys -t "$win" '/remote-control' Enter; sleep 8
  case "$(pane)" in
    *"Enable Remote Control"*)
      tm send-keys -t "$win" '1'; sleep 1; tm send-keys -t "$win" Enter; sleep 8
      echo "claude-rc-ensure: $WHO $label re-enabled"
      ;;
    *)
      echo "claude-rc-ensure: $WHO $label enable menu never appeared; leaving the session alone" >&2
      tm send-keys -t "$win" Escape
      return 0
      ;;
  esac
}

for w in $wins; do repair_window "$w"; done
exit 0
RCENSURE
chmod 755 /usr/local/bin/claude-rc-ensure

# ------------------------------------------------------- remote-control watchdog
# Remote Control wedges without the session dying: the pane still works and the phone can
# no longer drive it. This never restarts a unit and never kills tmux -- it delegates to
# claude-rc-ensure, which repairs the binding in place.
#
# ONE PLACE DECIDES WHETHER SOMETHING IS BROKEN, and it is claude-rc-ensure. This used to
# have its own copy of that judgement, and the copy was wrong in the worst possible way: it
# matched "Remote Control disconnected", which is precisely what ensure's own Disconnect
# step prints. The watchdog therefore saw the repair's side effect, called it a fault, and
# repaired again -- ten minutes apart, forever, tearing down healthy connections and
# spraying stray keystrokes into the prompt as messages.
#
# So there is no detection here any more, and no fails counter either: ensure exits
# immediately when there is nothing to fix, and rate-limits itself to one repair per user
# per hour. Duplicated state was what let the two layers disagree.
cat > /usr/local/bin/claude-rc-watchdog <<'RCWD'
#!/bin/bash
set -uo pipefail
for u in ${join(" ", local.nextjs_users)}; do
  id -u "$u" >/dev/null 2>&1 || continue
  pgrep -u "$u" -x claude >/dev/null 2>&1 || continue
  /usr/local/bin/claude-rc-ensure "$u" || true
done
RCWD
chmod 755 /usr/local/bin/claude-rc-watchdog

cat > /etc/systemd/system/claude-rc-watchdog.service <<'RCWDSVC'
[Unit]
Description=Repair Claude Remote Control when a session reports it failed

[Service]
Type=oneshot
ExecStart=/usr/local/bin/claude-rc-watchdog
RCWDSVC

cat > /etc/systemd/system/claude-rc-watchdog.timer <<'RCWDTIMER'
[Unit]
Description=Check for wedged Claude Remote Control sessions

[Timer]
OnBootSec=6min
OnUnitActiveSec=10min

[Install]
WantedBy=timers.target
RCWDTIMER
systemctl daemon-reload
systemctl enable --now claude-rc-watchdog.timer >/dev/null 2>&1 || true

# --------------------------------------------------------- agent enable watcher
# The units above are enabled only when a user's credentials already exist, and that check
# ran at boot. Someone who logs in to Claude afterwards used to wait for "the next setup
# run" -- an event they could not trigger -- or reach for sudo. This timer closes that gap:
# it re-runs the same guarded enable every few minutes, so logging in is the only step.
cat > /usr/local/bin/agents-enable <<'AGENTSENABLE'
#!/bin/bash
# Enable each user's agent units once their credentials exist. Idempotent and quiet.
set -uo pipefail
for u in ${join(" ", local.nextjs_users)}; do
  id -u "$u" >/dev/null 2>&1 || continue
  # Enable and start are checked SEPARATELY. `enable --now` can enable the unit and still
  # fail to start it -- remote control not up yet, say -- and after that `is-enabled` is
  # true forever, so a watcher keyed on it would never retry the start and the agent would
  # stay down until someone noticed. Keyed on is-active, this converges on the next tick.
  if [ -s "/home/$u/.claude/.credentials.json" ]; then
    systemctl enable "claude-rc@$u.service" >/dev/null 2>&1 || true
    systemctl is-active --quiet "claude-rc@$u.service"       || systemctl start "claude-rc@$u.service" >/dev/null 2>&1 || true
    # Seed accounts already retire sessions through the full watcher.
    case " ${join(" ", local.nextjs_codex_seed_users)} " in
      *" $u "*) ;;
      *)
        systemctl enable "agent-claude-retire@$u.service" >/dev/null 2>&1 || true
        systemctl is-active --quiet "agent-claude-retire@$u.service" || systemctl start --no-block "agent-claude-retire@$u.service" >/dev/null 2>&1 || true
        ;;
    esac
  fi
  if [ -s "/home/$u/.codex/auth.json" ]; then
    systemctl enable "codex-rc@$u.service" >/dev/null 2>&1 || true
    systemctl is-active --quiet "codex-rc@$u.service"       || systemctl start "codex-rc@$u.service" >/dev/null 2>&1 || true
    # A Codex thread for each folder agents-start opened, only for these accounts. --no-block:
    # a new folder costs a model turn, and this watcher must not wait on it.
    case " ${join(" ", local.nextjs_codex_seed_users)} " in *" $u "*)
      systemctl enable "codex-seed@$u.service" >/dev/null 2>&1 || true
      systemctl is-active --quiet "codex-seed@$u.service" || systemctl start --no-block "codex-seed@$u.service" >/dev/null 2>&1 || true
      ;;
    esac
  fi
  # The new-repo watch for the same accounts. It is independent of the Codex login above: an account that has
  # logged in to Claude only (or Codex only) still gets it, and it starts what is logged in and retries the
  # rest. A running one is left alone; it re-executes itself when its own file is replaced.
  if [ -s "/home/$u/.claude/.credentials.json" ] || [ -s "/home/$u/.codex/auth.json" ]; then
    case " ${join(" ", local.nextjs_codex_seed_users)} " in *" $u "*)
      systemctl enable "agent-session-sync@$u.service" >/dev/null 2>&1 || true
      systemctl is-active --quiet "agent-session-sync@$u.service" || systemctl start --no-block "agent-session-sync@$u.service" >/dev/null 2>&1 || true
      ;;
    esac
  fi
done
AGENTSENABLE
chmod 755 /usr/local/bin/agents-enable

cat > /etc/systemd/system/agents-enable.service <<'AESVC'
[Unit]
Description=Enable per-user agent units once their credentials exist

[Service]
Type=oneshot
ExecStart=/usr/local/bin/agents-enable
AESVC

cat > /etc/systemd/system/agents-enable.timer <<'AETIMER'
[Unit]
Description=Check for newly logged-in agent users

[Timer]
OnBootSec=2min
OnUnitActiveSec=5min

[Install]
WantedBy=timers.target
AETIMER

# ------------------------------------------------------- playwright system deps
# Installed once, as root, at provision time so that nobody needs `--with-deps` (which
# shells out to apt and therefore needs sudo) just to run the e2e suite. Playwright is
# asked what it wants rather than us pinning a package list that rots with each Ubuntu
# release -- the browser binaries themselves stay per-user and per-version.
if command -v npx >/dev/null 2>&1; then
  npx --yes playwright install-deps chromium >/dev/null 2>&1 \
    || echo "WARNING: playwright system deps not installed; e2e will need --with-deps"
fi

# ------------------------------------------------------------- polkit: own units
# systemctl talks to systemd over D-Bus, and D-Bus asks polkit, which by default demands
# interactive auth for managing system units. That is why restarting your own dev server
# needed `sudo systemctl restart ndev@$USER`. Everyone here has passwordless root anyway,
# so the sudo was never a barrier -- just friction on the most common command on the box,
# and friction that teaches people to reach for root by reflex.
#
# This grants each user start/stop/restart/reload on THEIR OWN instances of these templates
# and nothing else: ndev@bob and ndev@bob-* are bob's; bob still cannot touch ndev@alice.
mkdir -p /etc/polkit-1/rules.d
cat > /etc/polkit-1/rules.d/50-ndev-own-units.rules <<'POLKIT'
polkit.addRule(function(action, subject) {
  if (action.id !== "org.freedesktop.systemd1.manage-units") {
    return polkit.Result.NOT_HANDLED;
  }
  var verb = action.lookup("verb");
  var allowed = ["start", "stop", "restart", "reload", "reload-or-restart", "try-restart"];
  if (allowed.indexOf(verb) < 0) {
    return polkit.Result.NOT_HANDLED;
  }
  var unit = action.lookup("unit");
  // Claude/Codex stay one-per-user. ndev allows the bare user instance plus any
  // user-<slug> preview (multi-worktree publishes).
  var exact = ["claude-rc@", "codex-rc@"];
  for (var i = 0; i < exact.length; i++) {
    if (unit === exact[i] + subject.user + ".service") {
      return polkit.Result.YES;
    }
  }
  var prefix = "ndev@";
  if (unit.indexOf(prefix) === 0 && unit.slice(-8) === ".service") {
    var inst = unit.substring(prefix.length, unit.length - 8);
    if (inst === subject.user || inst.indexOf(subject.user + "-") === 0) {
      return polkit.Result.YES;
    }
  }
  return polkit.Result.NOT_HANDLED;
});
POLKIT
chmod 644 /etc/polkit-1/rules.d/50-ndev-own-units.rules
systemctl restart polkit 2>/dev/null || true

# ---------------------------------------------------------------- ndev registry
# hostname<TAB>port, one per line. ndev-register rewrites the cloudflared ingress from
# this file, so adding a project never means hand-editing YAML.
mkdir -p /var/lib/ndev /var/lib/ndev/instances
touch /var/lib/ndev/registry
chmod 666 /var/lib/ndev/registry

# ---------------------------------------------------------------- zone lookup
# One place that answers "which zone does this user publish to" and "which tunnel serves
# that zone". Both ndev and ndev-register read it, so the mapping cannot drift between the
# thing that builds a hostname and the thing that validates it -- which would be a
# privilege bug, not just an inconsistency, since ndev-register runs as root.
cat > /usr/local/bin/ndev-zone <<'ZONE'
#!/bin/bash
set -euo pipefail
case "$${1:-}" in
  --tunnel)
    case "$${2:-}" in
${local.nextjs_zone_arms}
      *) exit 1 ;;
    esac ;;
  *)
    case "$${1:-}" in
${local.nextjs_user_arms}
      *) exit 0 ;;   # unknown user: no zone, callers must refuse
    esac ;;
esac
ZONE
chmod 755 /usr/local/bin/ndev-zone

# Regenerates one zone's cloudflared ingress from that zone's registry. Split out so the
# publish path and the boot path build the config the same way -- when they were separate,
# boot wrote a 404-only config and silently dropped every already-published hostname.
cat > /usr/local/bin/ndev-rebuild <<'REBUILD'
#!/bin/bash
set -euo pipefail
ZONE="$1"
TUNNEL_ID=$(/usr/local/bin/ndev-zone --tunnel "$ZONE")
REGISTRY=/var/lib/ndev/registry-$ZONE
# Written to a temp file and compared: an unchanged config must not touch the live one,
# because every rewrite otherwise invites a reload of a tunnel that had nothing to learn.
TMP=$(mktemp)
{
  echo "tunnel: $TUNNEL_ID"
  echo "credentials-file: /etc/cloudflared/creds-$ZONE.json"
  echo "ingress:"
  # Reserved infrastructure route, before project routes so a stale registry row
  # cannot turn SSH into an HTTP application. Other zones remain HTTP-only.
  if [ "$ZONE" = "${local.dolphin_domain}" ]; then
    echo "  - hostname: ssh.${local.dolphin_domain}"
    echo "    service: ssh://127.0.0.1:22"
  fi
  if [ -f "$REGISTRY" ]; then
    while IFS=$'\t' read -r h p rest; do
      [ -n "$h" ] || continue
      [ "$h" != "ssh.${local.dolphin_domain}" ] || continue
      echo "  - hostname: $h"
      echo "    service: http://127.0.0.1:$p"
    done < "$REGISTRY"
  fi
  echo "  - service: http_status:404"
} > "$TMP"

if cmp -s "$TMP" "/etc/cloudflared/config-$ZONE.yml" 2>/dev/null; then
  rm -f "$TMP"
  exit 0            # unchanged: caller has nothing to reload
fi
mv "$TMP" "/etc/cloudflared/config-$ZONE.yml"
exit 10             # changed: caller should restart this zone's connector
REBUILD
chmod 755 /usr/local/bin/ndev-rebuild


cat > /usr/local/bin/ndev-register <<'REG'
#!/bin/bash
# ndev-register <hostname> <port> <user> <projectdir>
#
# Records a published project, rewrites the cloudflared ingress, and enables the systemd
# unit that actually runs it. Runs as root via sudoers, so it validates every argument
# rather than trusting the caller -- the kids' accounts hold no other privilege and this
# is the single door through it.
#
# Instance label is the hostname left-label (ejc3, ejc3-dolphin-nav-jargon). Multiple
# labels per user stay up concurrently; each has its own env file and ndev@<label> unit.
set -euo pipefail
HOST="$1"; PORT="$2"; WHO="$3"; DIR="$4"
if [ "$HOST" = "ssh.${local.dolphin_domain}" ]; then
  echo "refusing: $HOST is reserved for SSH" >&2; exit 1
fi

# The caller's zone decides what they may publish. Previously this hardcoded one domain,
# which is the check that has to change for a second project -- and it must stay a check:
# this script runs as root via sudoers, so the hostname is attacker-controlled input.
ZONE=$(/usr/local/bin/ndev-zone "$WHO")
case "$ZONE" in "") echo "refusing: $WHO has no publishing zone" >&2; exit 1 ;; esac
case "$HOST" in
  *".$ZONE") ;;
  *) echo "refusing: $HOST is not under $ZONE (the zone for $WHO)" >&2; exit 1 ;;
esac
LABEL="$${HOST%.$ZONE}"
# Hostnames must be $USER or $USER-<slug> under their zone -- no bare unrelated names.
case "$LABEL" in
  "$WHO"|"$WHO"-*) ;;
  *) echo "refusing: $HOST must be $WHO.$ZONE or $WHO-<slug>.$ZONE" >&2; exit 1 ;;
esac
case "$LABEL" in
  *[!a-z0-9-]*|"") echo "refusing: bad instance label $LABEL" >&2; exit 1 ;;
esac
case "$PORT" in ''|*[!0-9]*) echo "refusing: bad port $PORT" >&2; exit 1 ;; esac
id "$WHO" >/dev/null 2>&1 || { echo "refusing: no such user $WHO" >&2; exit 1; }

# A user may only publish as themselves. Without this, colton could register a service
# that runs as connor, since sudoers cannot express "only your own username".
if [ -n "$${SUDO_USER:-}" ] && [ "$SUDO_USER" != "root" ] && [ "$SUDO_USER" != "$WHO" ]; then
  echo "refusing: $SUDO_USER may not publish as $WHO" >&2; exit 1
fi
case "$DIR" in "/home/$WHO"|"/home/$WHO"/*) ;; *) echo "refusing: $DIR is outside /home/$WHO" >&2; exit 1 ;; esac
[ -f "$DIR/package.json" ] || { echo "refusing: no package.json in $DIR" >&2; exit 1; }

# One registry and one cloudflared config PER ZONE. A single shared registry would mean
# rewriting both tunnels' ingress on every publish, so a malformed entry from one project
# could break the other -- the exact coupling the separate tunnels exist to avoid.
# Shared with ndev-prune and setup and held to exit (write -> rebuild -> enable), so a prune
# cannot classify this label mid-publish or delete what this publish just wrote. fd 9 is
# reused only when it already is this lock file, and flock runs either way: it returns at
# once only when that open file really holds the lock. No environment variable is consulted;
# the users' `NOPASSWD: ALL` sudo rule implies SETENV, so one would be trivially spoofed.
[ "$(readlink /proc/self/fd/9 2>/dev/null)" = "$(readlink -f /var/lib/ndev/.lock)" ] || exec 9>/var/lib/ndev/.lock
flock -w 300 9 || { echo "refusing: another ndev publish or prune is still running; try again" >&2; exit 1; }
REGISTRY=/var/lib/ndev/registry-$ZONE
grep -v -P "^\Q$HOST\E\t" "$REGISTRY" > "$REGISTRY.new" 2>/dev/null || true
printf '%s\t%s\t%s\t%s\n' "$HOST" "$PORT" "$WHO" "$DIR" >> "$REGISTRY.new"
sort -u "$REGISTRY.new" > "$REGISTRY" && rm -f "$REGISTRY.new"

# Per-instance env: ndev@<label> reads this. Concurrent publishes for one user each keep
# their own file; writing here no longer clobbers another label's DIR/PORT.
mkdir -p /var/lib/ndev/instances
printf 'HOST=%s\nPORT=%s\nDIR=%s\nWHO=%s\n' "$HOST" "$PORT" "$DIR" "$WHO" > "/var/lib/ndev/instances/$LABEL.env"
# Legacy path kept in sync for the primary ($WHO) label so older helpers that still read
# /var/lib/ndev/$WHO.env (agent-dir, kid-agents) keep working until they are updated.
if [ "$LABEL" = "$WHO" ]; then
  printf 'HOST=%s\nPORT=%s\nDIR=%s\nWHO=%s\n' "$HOST" "$PORT" "$DIR" "$WHO" > "/var/lib/ndev/$WHO.env"
fi

# %i is the label, not always a unix user. Drop-in forces the real account so
# ndev@ejc3-foo runs as ejc3 with HOME under /home/ejc3.
DROP_DIR="/etc/systemd/system/ndev@$LABEL.service.d"
mkdir -p "$DROP_DIR"
cat > "$DROP_DIR/user.conf" <<EOF
[Service]
User=$WHO
Group=$WHO
WorkingDirectory=/home/$WHO
Environment=HOME=/home/$WHO
EOF

# ndev-rebuild exits 10 when it changed the config, 0 when it did not. Capture it rather
# than letting set -e abort, and restart ONLY on a real change -- a publish that changes
# nothing must not disturb anyone else's hostname on this tunnel.
CHANGED=0
/usr/local/bin/ndev-rebuild "$ZONE" || CHANGED=$?
if [ "$CHANGED" = "10" ]; then
  systemctl restart "cloudflared@$ZONE"
else
  systemctl is-active --quiet "cloudflared@$ZONE" || systemctl start "cloudflared@$ZONE"
fi
true
systemctl daemon-reload
systemctl enable --now "ndev@$LABEL.service" >/dev/null 2>&1 || systemctl restart "ndev@$LABEL.service"
echo "registered $HOST -> 127.0.0.1:$PORT (ndev@$LABEL, enabled at boot)"
REG
chmod 755 /usr/local/bin/ndev-register

# Deleting a checkout does not unpublish it. Its ndev@<label> unit, env file, drop-in,
# registry row and ingress route all outlived the directory: in September 2026 two deleted
# worktrees under ~skevh/worktrees each restarted 2,859 times, and setup-sync reported
# failure every ten minutes because enabled units were not active. ndev@.service's
# ExecCondition now stops the loop; this removes the leftovers.
cat > /usr/local/bin/ndev-prune <<'PRUNE'
#!/bin/bash
# ndev-prune -- retire every published project whose directory no longer exists.
#
# A label is dead only when EVERY env file recorded for it (instances/<label>.env and, for
# a user's base label, the legacy /var/lib/ndev/<label>.env) names a DIR that is not a
# directory. For a dead label it stops and disables ndev@<label>, removes that label's
# registry rows, rebuilds the affected zones' ingress with ndev-rebuild (the same code
# ndev-register and boot use) and restarts only a tunnel whose config changed, then removes
# the env files and the drop-in. A label with a live DIR is never touched, and a second run
# finds nothing to do. DNS needs nothing: each zone has one wildcard record.
set -euo pipefail
NDEV=/var/lib/ndev

# Shared with ndev-register and setup and held to exit, so a publish can never land between
# deciding a label is dead and deleting its records, and the two never edit a registry at
# once. When setup already holds it, it passes the locked file down as fd 9; flock on that
# same open file returns at once, where opening the file again would wait on setup forever.
[ "$(readlink /proc/self/fd/9 2>/dev/null)" = "$(readlink -f "$NDEV/.lock")" ] || exec 9>"$NDEV/.lock"
flock -w 600 9 || { echo "ndev-prune: timed out waiting for $NDEV/.lock" >&2; exit 1; }
rm -f "$NDEV"/.prune.*        # left by a run that was killed; only prune makes them, under this lock
TMP=$(mktemp "$NDEV/.prune.XXXXXX")
trap 'rm -f "$TMP"' EXIT

field() { sed -n "s/^$1=//p" "$2" | head -n 1; }
is_user() { case " ${join(" ", local.nextjs_users)} " in *" $1 "*) return 0 ;; esac; return 1; }
# The env files that describe a label; the legacy one counts only for a real user's base label.
records() {
  local f
  for f in "$NDEV/instances/$1.env" "$NDEV/$1.env"; do
    [ -f "$f" ] || continue
    if [ "$f" = "$NDEV/$1.env" ] && ! is_user "$1"; then continue; fi
    echo "$f"
  done
}
# dead <label>: true only when it has records and every one names a missing dir under /home.
dead() {
  local f dir found=1
  for f in $(records "$1"); do
    dir=$(field DIR "$f")
    case "$dir" in
      /home/?*) ;;
      *) echo "ndev-prune: leaving $1 alone: $f has DIR='$dir'" >&2; return 1 ;;
    esac
    [ ! -d "$dir" ] || return 1
    found=0
  done
  return "$found"
}
hosts_of() { local f; for f in $(records "$1"); do field HOST "$f"; done; }
dirs_of() { local f; for f in $(records "$1"); do field DIR "$f"; done | sort -u; }

# Two kinds of state outlive a run that could not finish, and both are retried here:
#   .retry-<zone>      that zone's rebuild or tunnel restart failed. By the next run its
#                      registry may already be clean (a cross-zone alias row leaves no other
#                      trace), so the marker is what brings the zone back for a rebuild, and it
#                      forces the restart even when ndev-rebuild reports no change.
#   .retained-<label>  prune disabled the label but kept its records for that retry. If its
#                      directory is back by now, it is re-published rather than left disabled.
ZONES="" RZ="" RESTORE_FAILED=""
for m in "$NDEV"/.retry-*; do [ -f "$m" ] && ZONES="$ZONES $${m#"$NDEV"/.retry-}"; done

# restore <label>: put back the label's own registry row (as ndev-register writes it), queue
# its zone for a rebuild, and re-enable its unit.
restore() {
  local f host port who dir zone reg
  f=$(records "$1" | head -n 1)
  host=$(field HOST "$f"); port=$(field PORT "$f"); who=$(field WHO "$f"); dir=$(field DIR "$f")
  zone=$(/usr/local/bin/ndev-zone "$who" 2>/dev/null || true)
  case "$host" in
    ?*".$zone")
      reg="$NDEV/registry-$zone"
      touch "$reg"
      { grep -v -P "^\Q$host\E\t" "$reg" || true; printf '%s\t%s\t%s\t%s\n' "$host" "$port" "$who" "$dir"; } | sort -u > "$TMP"
      cmp -s "$TMP" "$reg" || cat "$TMP" > "$reg"
      RZ="$RZ $zone" ;;
    *) echo "ndev-prune: WARNING $1: cannot tell the zone of '$host'; run ndev there to restore its route" ;;
  esac
  # The marker is the only thing that brings a live-again label back to this function, so
  # it goes only once the unit is really enabled; a failure keeps (or creates) it.
  if systemctl enable --now "ndev@$1.service" >/dev/null 2>&1; then
    rm -f "$NDEV/.retained-$1"
  else
    echo "ndev-prune: WARNING could not re-enable ndev@$1; the next run retries"
    touch "$NDEV/.retained-$1"
    RESTORE_FAILED=1
  fi
}

for m in "$NDEV"/.retained-*; do
  [ -f "$m" ] || continue
  label="$${m#"$NDEV"/.retained-}"
  case "$label" in *[!a-z0-9-]*|"") rm -f "$m"; continue ;; esac
  if [ -z "$(records "$label")" ]; then
    rm -f "$m"
  elif ! dead "$label"; then
    echo "ndev-prune: $label's project dir is back; re-publishing it"
    restore "$label"
  fi
done
ZONES="$ZONES $RZ" RZ=""

LABELS=$(
  for f in "$NDEV"/instances/*.env; do [ -f "$f" ] && basename "$f" .env; done
  for f in "$NDEV"/*.env; do [ -f "$f" ] && is_user "$(basename "$f" .env)" && basename "$f" .env; done
  true
)
DEAD=""
for label in $(printf '%s\n' "$LABELS" | sort -u); do
  case "$label" in *[!a-z0-9-]*|"") echo "ndev-prune: skipping odd label '$label'"; continue ;; esac
  dead "$label" || continue
  echo "ndev-prune: $label is dead ($(dirs_of "$label" | tr '\n' ' ')gone); unpublishing"
  DEAD="$DEAD $label"
  systemctl disable --now "ndev@$label.service" >/dev/null 2>&1 || echo "ndev-prune: WARNING could not disable ndev@$label"
  systemctl reset-failed "ndev@$label.service" >/dev/null 2>&1 || true
done
[ -n "$DEAD$${ZONES// /}" ] || exit 0

# Registry rows: a row belongs to a dead label when it carries one of the label's hostnames
# OR its recorded project dir. The dir match is what catches an alias in another zone, such
# as a pinned route (local.nextjs_pinned_routes) to the same checkout. A row is dropped only
# when its own recorded dir is empty or gone too, so a row pointing at a live checkout survives.
LZ=""      # label@zone pairs: which zones each dead label's cleanup depends on
for reg in "$NDEV"/registry-*; do
  [ -f "$reg" ] || continue
  zone="$${reg#"$NDEV"/registry-}"
  case "$zone" in *.new) continue ;; esac
  hosts="" dirs="" touched=""
  for label in $DEAD; do
    mine=""
    for h in $(hosts_of "$label"); do
      case "$h" in *".$zone") hosts="$hosts $h"; mine=1 ;; esac
    done
    for d in $(dirs_of "$label"); do
      dirs="$dirs $d"
      if awk -F'\t' -v d="$d" '$4 == d { found = 1 } END { exit !found }' "$reg"; then mine=1; fi
    done
    [ -z "$mine" ] || { LZ="$LZ $label@$zone"; touched=1; }
  done
  [ -n "$touched" ] || continue
  ZONES="$ZONES $zone"
  while IFS= read -r line || [ -n "$line" ]; do
    IFS=$'\t' read -r h _ _ d _ <<<"$line"
    drop=""
    case " $hosts " in *" $h "*) drop=1 ;; esac
    if [ -n "$d" ]; then case " $dirs " in *" $d "*) drop=1 ;; esac; fi
    if [ -n "$drop" ] && { [ -z "$d" ] || [ ! -d "$d" ]; }; then
      echo "ndev-prune: removed $h from $zone" >&2
      continue
    fi
    printf '%s\n' "$line"
  done < "$reg" > "$TMP"
  # The marker goes down BEFORE the rows do: a cross-zone alias row is this zone's only link
  # to the dead project, so a run killed between here and rebuild_zones would otherwise
  # leave nothing that tells the next run this zone's ingress is stale.
  if ! cmp -s "$TMP" "$reg"; then
    touch "$NDEV/.retry-$zone"
    cat "$TMP" > "$reg"
  fi
done

# A zone is rebuilt whenever a dead label's host or dir belongs to it, not only when its
# registry changed in this run, so a run interrupted after the registry edit still fixes the
# ingress next time. Only a zone whose config changed (or that is owed a retry) is restarted.
FAILED=""
rebuild_zones() {
  local zone changed owed
  for zone in $(printf '%s\n' "$@" | sort -u); do
    owed=""
    [ ! -f "$NDEV/.retry-$zone" ] || owed=1
    # Marked before anything is attempted and cleared only on success, so a failed rebuild,
    # a failed restart or a killed run all leave the zone owed to the next run -- including
    # a restart that failed after the config was already written, which the next rebuild
    # would otherwise report as unchanged.
    touch "$NDEV/.retry-$zone"
    changed=0
    /usr/local/bin/ndev-rebuild "$zone" || changed=$?
    if [ "$changed" = 0 ] && [ -n "$owed" ]; then changed=10; fi
    case "$changed" in
      10)
        if systemctl restart "cloudflared@$zone"; then
          rm -f "$NDEV/.retry-$zone"
        else
          echo "ndev-prune: WARNING cloudflared@$zone did not restart"
          FAILED="$FAILED $zone"
        fi ;;
      0) rm -f "$NDEV/.retry-$zone" ;;
      *)
        echo "ndev-prune: WARNING ndev-rebuild $zone failed ($changed)"
        FAILED="$FAILED $zone" ;;
    esac
  done
}
rebuild_zones $ZONES

# Last, so an interrupted run leaves the env files and the next run finishes the job. A
# label whose zone failed keeps its records, marked .retained-<label>, because they are the
# only state the next run can find it by. Each label is re-checked before anything goes.
RC=0
for label in $DEAD; do
  keep=""
  for pair in $LZ; do
    [ "$${pair%@*}" = "$label" ] || continue
    case " $FAILED " in *" $${pair#*@} "*) keep="$${pair#*@}" ;; esac
  done
  if [ -n "$keep" ]; then
    echo "ndev-prune: keeping $label's records so the next run retries $keep"
    touch "$NDEV/.retained-$label"
    RC=1
    continue
  fi
  if ! dead "$label"; then
    if [ -n "$(records "$label")" ]; then
      echo "ndev-prune: $label's project dir is back; re-publishing it"
      restore "$label"
    fi
    continue
  fi
  rm -f "$NDEV/instances/$label.env" "$NDEV/.retained-$label"
  if is_user "$label"; then rm -f "$NDEV/$label.env"; fi
  rm -rf "/etc/systemd/system/ndev@$label.service.d"
done
[ -z "$${RZ// /}" ] || rebuild_zones $RZ
[ -z "$FAILED$RESTORE_FAILED" ] || RC=1
systemctl daemon-reload
exit "$RC"
PRUNE
chmod 755 /usr/local/bin/ndev-prune

# Daily, at night, as well as on every setup run: with ExecCondition a dead project no
# longer loops, but its hostname would keep a route to a closed port until setup next ran.
# Nightly because a prune restarts the zone's cloudflared, briefly dropping its connections.
cat > /etc/systemd/system/ndev-prune.service <<'UNIT'
[Unit]
Description=Unpublish ndev projects whose directory has been deleted

[Service]
Type=oneshot
ExecStart=/usr/local/bin/ndev-prune
UNIT
cat > /etc/systemd/system/ndev-prune.timer <<'UNIT'
[Unit]
Description=Nightly ndev-prune

[Timer]
OnCalendar=*-*-* 09:30:00 UTC
Persistent=true

[Install]
WantedBy=timers.target
UNIT

# ---------------------------------------------------------------- durability
# WHY THESE UNITS EXIST: this box is a spot instance, so AWS reclaims it and restarts it
# without warning -- twice in one hour on 2026-07-25. cloudflared came back on its own
# (it is a systemd service) but the `next dev` processes did not, because they had been
# started by hand in a tmux session. The tunnel kept resolving and forwarding to a dead
# port, so every URL authenticated correctly and then 502'd.
#
# On-demand would not have fixed this. Instances still reboot for host maintenance and
# kernel updates; the purchase model only changes how OFTEN. Durability has to come from
# something that restarts the work, which is what these units are.

cat > /usr/local/bin/ndev-run <<'RUN'
#!/bin/bash
# Started by ndev@<label>.service. Reads what ndev-register recorded and serves it.
# %i is the hostname left-label (ejc3 or ejc3-<slug>), not necessarily a unix user.
#
# `ndev-run --check <label>` is the unit's ExecCondition. Exit 1 there means "skip this
# start": systemd leaves the unit inactive rather than failed, and Restart=always does not
# apply to a skipped condition. Without it a deleted checkout made `cd` fail, and the unit
# restarted every 10 seconds forever.
set -euo pipefail
CHECK=""
if [ "$${1:-}" = "--check" ]; then CHECK=1; shift; fi
LABEL="$1"
ENVF="/var/lib/ndev/instances/$LABEL.env"
# Legacy single-file layout (pre multi-instance): /var/lib/ndev/$USER.env
if [ ! -f "$ENVF" ] && [ -f "/var/lib/ndev/$LABEL.env" ]; then
  ENVF="/var/lib/ndev/$LABEL.env"
fi
DIR=""
[ ! -f "$ENVF" ] || . "$ENVF"
WHY=""
if [ ! -f "$ENVF" ]; then
  WHY="$LABEL has not published a project yet"
elif [ -z "$DIR" ] || [ ! -d "$DIR" ]; then
  WHY="ndev@$LABEL: project dir $DIR is gone; run 'sudo ndev-prune' or re-publish with ndev"
fi
if [ -n "$WHY" ]; then
  echo "$WHY" >&2
  [ -z "$CHECK" ] || exit 1
  exit 0    # removed while starting: one restart, then the condition skips it
fi
[ -z "$CHECK" ] || exit 0
cd "$DIR"
# node_modules lives on the root volume and survives reboots, but a fresh volume (or a
# dependency change) would otherwise leave the service crash-looping on a missing module.
[ -d node_modules ] || { echo "installing dependencies..."; pnpm install || npm install; }
# Prefer `npm run dev` so package.json lifecycle hooks fire. dolphin-labs generates a
# git-ignored dataset in `predev`; running `next dev` directly skipped it and every page
# 500'd on a missing import -- which reads as a broken checkout, not a missing build step.
if node -e 'process.exit(require("./package.json").scripts && require("./package.json").scripts.dev ? 0 : 1)' 2>/dev/null; then
  exec npm run dev -- --port "$PORT" --hostname 127.0.0.1
fi
exec npx next dev --port "$PORT" --hostname 127.0.0.1
RUN
chmod 755 /usr/local/bin/ndev-run

cat > /etc/systemd/system/ndev@.service <<'UNIT'
[Unit]
Description=next dev server for %i (published through that user's zone tunnel)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
# Default assumes %i is a unix user (ejc3, colton). Prefixed labels (ejc3-foo) get a
# drop-in from ndev-register that sets User=/Group=/HOME to the real account.
User=%i
WorkingDirectory=/home/%i
Environment=HOME=/home/%i
Environment=NODE_ENV=development
# Skip (inactive, not failed, no restart) when nothing is published or its dir is gone.
ExecCondition=/usr/local/bin/ndev-run --check %i
ExecStart=/usr/local/bin/ndev-run %i
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
UNIT

# Claude's --remote-control is the interactive TUI and refuses to run without a pty --
# piping it anywhere makes it fall into --print mode and exit. systemd gives a service no
# pty, so it runs inside tmux, on a dedicated socket so it never collides with the
# interactive t-claude session the kid may also have open.
# Where the agents should sit: the project the user actually published, so that the thing
# being served and the thing being edited are the same directory by construction. Falls
# back to $HOME, which matters on a fresh box -- before anyone has run ndev there is no
# project, and a unit pointed at a non-existent directory refuses to start at all.
cat > /usr/local/bin/agent-dir <<'ADIR'
#!/bin/bash
WHO="$1"
ENVF=""
[ -f "/var/lib/ndev/instances/$WHO.env" ] && ENVF="/var/lib/ndev/instances/$WHO.env"
[ -z "$ENVF" ] && [ -f "/var/lib/ndev/$WHO.env" ] && ENVF="/var/lib/ndev/$WHO.env"
DIR=""
[ -n "$ENVF" ] && . "$ENVF"
[ -n "$DIR" ] && [ -d "$DIR" ] || DIR="/home/$WHO"

# Anchor on the REPO ROOT, not the directory ndev happens to publish.
#
# t-claude keys a tmux window by its folder, ndev records the Next.js app dir (.../web), and
# the docs tell people to run `cd ~/<repo> && t-claude` from the root. Those are two
# different folders, so the managed session and the one a person starts were guaranteed to
# be different windows -- both running claude, and attaching landed you in the wrong one.
# Anchoring here makes them the same window, and gives claude the whole repo besides.
ROOT="$(sudo -u "$WHO" git -C "$DIR" rev-parse --show-toplevel 2>/dev/null)"
[ -n "$ROOT" ] && [ -d "$ROOT" ] && DIR="$ROOT"
printf '%s\n' "$DIR"
ADIR
chmod 755 /usr/local/bin/agent-dir

# Regenerates a user's ~/Documents/Codex/AGENTS.md from the repos actually on disk.
# GENERATED because a kid can add a second project at any time, and a hardcoded path would
# then be wrong. Runs at boot and from the nightly updater.
cat > /usr/local/bin/kid-agents-refresh <<'KIDAGENTS'
#!/bin/bash
set -uo pipefail
WHO="$${1:?usage: kid-agents-refresh <user>}"
id "$WHO" >/dev/null 2>&1 || { echo "no such user $WHO" >&2; exit 1; }
HOMEDIR="/home/$WHO"
OUT="$HOMEDIR/Documents/Codex/AGENTS.md"
install -d -o "$WHO" -g "$WHO" -m 755 "$HOMEDIR/Documents/Codex"

HOST=""; PORT=""
if [ -f "/var/lib/ndev/instances/$WHO.env" ]; then
  . "/var/lib/ndev/instances/$WHO.env"
elif [ -f "/var/lib/ndev/$WHO.env" ]; then
  . "/var/lib/ndev/$WHO.env"
fi

# git must run AS the user: root gets "dubious ownership" on a user-owned repo and every
# command returns empty, which silently produces a project list with no projects in it.
#
# Built in this loop rather than inside `sudo -u ... bash -c '...'`. In that form the
# markdown backticks landed inside double quotes in the inner shell and were executed as
# command substitution -- `~/%s` became an attempt to run /home/<user>/%s, and one repo
# came out as three garbled lines. Here the backticks are backslash-escaped and never
# reach a nested shell.
BT='`'
REPOS=""
for d in "$HOMEDIR"/*/; do
  [ -d "$d/.git" ] || continue
  n=$(basename "$d")
  r=$(sudo -u "$WHO" git -C "$d" remote get-url origin 2>/dev/null | sed 's|https://github.com/||;s|\.git$||')
  b=$(sudo -u "$WHO" git -C "$d" branch --show-current 2>/dev/null)
  REPOS="$${REPOS}- $${BT}~/$${n}$${BT} — $${r:-no remote} (branch $${BT}$${b:-detached}$${BT})
"
done
REPOS=$(printf '%s' "$REPOS")

# Fail loudly rather than shipping an empty list. The metal-box generator produced one on
# its first run and `|| true` hid it; the file looked fine and told an agent nothing.
if [ -z "$REPOS" ]; then
  echo "kid-agents-refresh: found no git repos for $WHO -- keeping existing AGENTS.md" >&2
  [ -s "$OUT" ] && exit 0
  REPOS="- (no git repositories yet -- ask the user what to work on)"
fi

TMP=$(mktemp)
{
  printf '# Read this first\n\n'
  printf 'You have been started in an empty scratch folder under Documents/Codex/<date>/<task>/.\n'
  printf '**That folder is not the project.** The real work is in one of these:\n\n'
  printf '%s\n\n' "$REPOS"
  printf 'They are writable inside your sandbox. Run commands from the project directory.\n\n'
  printf '## The dev server is already running -- do not start one\n\n'
  if [ -n "$HOST" ]; then
    printf 'This project is live at https://%s on port %s.\n\n' "$HOST" "$PORT"
  fi
  printf 'It is a systemd service that starts at boot and restarts if it crashes. Running\n'
  printf '`next dev` or `npm run dev` yourself collides on the port and breaks the live site.\n\n'
  printf '**Your sandbox may have no network access, even to localhost.** When it does not,\n'
  printf '`curl http://localhost:...` fails identically whether the server is healthy or truly\n'
  printf 'stopped, so it tells you nothing. Never conclude from a failed curl that it is down.\n'
  printf 'Check the service instead -- these need no network:\n\n'
  printf '```bash\n'
  printf 'systemctl is-active ndev@%s      # "active" means the site is up\n' "$WHO"
  printf 'journalctl -u ndev@%s -n 50      # recent output, including compile errors\n' "$WHO"
  printf 'sudo systemctl restart ndev@%s   # only if a change needs a full restart\n' "$WHO"
  printf '```\n\n'
  printf 'Next.js hot-reloads on save, so most edits need no restart at all.\n\n'
  printf '## This machine\n\n'
  printf -- '- You have **full passwordless sudo**. Install whatever you need.\n'
  printf -- '- Your home directory persists across reboots and is backed up daily.\n'
  printf -- '- `git` is authenticated as your own GitHub account, and `vercel` as your own\n'
  printf '  Vercel account. Both kids share one Vercel project, so pushing to `main`\n'
  printf '  deploys the shared site.\n'
} > "$TMP"
install -m 644 -o "$WHO" -g "$WHO" "$TMP" "$OUT"
rm -f "$TMP"
echo "wrote $OUT ($(wc -c < "$OUT") bytes, $(printf '%s' "$REPOS" | grep -c '^- ') repo(s))"
KIDAGENTS
chmod 755 /usr/local/bin/kid-agents-refresh

# Runs t-claude itself, on the user's own tmux server -- deliberately the same one an
# interactive `t-claude` resolves to (both use the per-user socket directory under the
# account's home, set by ~/.zshrc and the claude-rc@ unit), and NOT a separate
# "-L agents" socket. Earlier this ran bare `claude --remote-control` isolated on its own
# socket specifically to avoid colliding with an interactive t-claude session; the isolation
# is no longer wanted -- the remote-control session from the phone and a session opened by
# SSHing in and running `t-claude` should be the SAME session, not two independent ones.
# Since t-claude computes the session name from the folder path (no explicit name given
# here), the phone-launched session and one opened later by hand in the same directory
# resolve to the identical tmux session and are picked up, not duplicated.
#
# `t-claude --remote-control` passes --remote-control straight through to claude
# (t-claude.zsh, ejc3/t-claude) -- everything it does not itself recognise is relayed
# verbatim rather than silently dropped.
# Install the gate before publishing the launcher, including when the timer is already running.
${local.agent_session_sync_install}
cat > /usr/local/bin/agents-start <<'AGENTS'
#!/bin/bash
# NOT set -e: t-claude's final step attaches to the tmux session, which fails harmlessly
# here ("open terminal failed: not a terminal") since systemd gives this no tty -- by that
# point the session, window and claude launch have already succeeded. -e would treat that
# expected failure as agents-start itself having failed.
set -uo pipefail
WHO="$1"
export HOME="/home/$WHO"
# This user's tmux server: private socket directory under their own home (falling back to /tmp
# only while a pre-migration server is still live in /tmp/tmux-<uid>/default).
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
WORKDIR="$(/usr/local/bin/agent-dir "$WHO")"
# Every selected folder, even if Claude is retired there, for codex-seed@<user>.
DIRS_STATE="$HOME/.local/state/agents-start"
mkdir -p "$DIRS_STATE"
DIRS_NEW=$(mktemp "$DIRS_STATE/dirs.XXXXXX")

launch_claude_rc() {
  # --auto uses --continue when transcripts exist; the interactive picker would wait
  # forever for a keypress under systemd.
  zsh -c '
    cd -- "$1" || exit 1
    if [ -x /usr/local/bin/agent-session-sync ]; then
      /usr/local/bin/agent-session-sync --check-claude-rc "$PWD" || exit 0
      export TCLAUDE_RC_GATE=/usr/local/bin/agent-session-sync
    fi
    source ~/.config/t-claude.zsh 2>/dev/null || { echo "agents-start: t-claude.zsh missing" >&2; exit 1; }
    printf "agents-start: invoking t-claude for %s in %s\n" "$2" "$PWD"
    t-claude --auto --remote-control
  ' agents-start "$1" "$WHO" </dev/null
}

printf '%s\n' "$WORKDIR" > "$DIRS_NEW"
launch_claude_rc "$WORKDIR"

# Extra managed folders (added 2026-09-25 by Claude, Starfall Arena handoff to Connor). Optional,
# per user: ~/.config/agent-extra-dirs lists one folder per line (# comments and blanks skipped).
# Each gets the same `t-claude --auto --remote-control` as WORKDIR above: its own tmux window,
# keyed by folder, resuming that folder's newest conversation. No file = no change. Revert with
# the .bak-20260925 copy beside this script.
EXTRA="$HOME/.config/agent-extra-dirs"
if [ -f "$EXTRA" ]; then
  while IFS= read -r XD || [ -n "$XD" ]; do
    case "$XD" in ''|'#'*) continue ;; esac
    [ -d "$XD" ] || { echo "agents-start: $WHO extra dir $XD missing, skipped" >&2; continue; }
    [ "$XD" = "$WORKDIR" ] && continue
    launch_claude_rc "$XD"
    printf '%s\n' "$XD" >> "$DIRS_NEW"
  done < "$EXTRA"
fi
# Every folder with session activity in the last 30 days (owner, 2026-10-13): prompted in a Claude
# conversation, or marked for interactive use (claude-interactive in its git dir). The same rule as
# fcvm-claude-rc and agent-session-sync: /usr/local/bin/agent-active-dirs. A folder nobody prompted
# stays closed; agent-extra-dirs selects additional folders independently of activity.
while IFS= read -r XD; do
  [ -d "$XD" ] || continue
  [ "$XD" = "$WORKDIR" ] && continue
  grep -qxF -- "$XD" "$DIRS_NEW" && continue
  launch_claude_rc "$XD"
  printf '%s\n' "$XD" >> "$DIRS_NEW"
done < <(/usr/local/bin/agent-active-dirs --home "$HOME" 2>/dev/null)
mv -f "$DIRS_NEW" "$DIRS_STATE/dirs"

# Durability at LAUNCH, not by later detection. --auto resumes the user's conversation, and a
# resumed conversation carries a Remote Control binding that is dead whenever the process that
# owned it is gone. Handing that over "started but unreachable" is how the user finds out on
# their phone. Give claude a moment to render, then repair before reporting success.
sleep 20
/usr/local/bin/claude-rc-ensure "$WHO" || true
AGENTS
chmod 755 /usr/local/bin/agents-start

cat > /etc/systemd/system/claude-rc@.service <<'UNIT'
[Unit]
Description=Claude Code (t-claude) with remote control for %i
After=network-online.target
Wants=network-online.target

[Service]
# oneshot + RemainAfterExit, not forking -- same fix as codex-rc@ below and for the same
# reason: t-claude's `tmux new-session` daemonises the tmux SERVER independently of the
# process that called it, so the launching zsh/bash returns quickly regardless of whether
# any child survives. Type=forking expects a forked child for systemd to adopt; there
# isn't one, so the unit flips to failed even though the session was created successfully.
Type=oneshot
RemainAfterExit=yes
User=%i
Environment=HOME=/home/%i
Environment=TERM=xterm-256color
WorkingDirectory=/home/%i
ExecStart=/usr/local/bin/agents-start %i
# No Restart=, matching codex-rc@ below exactly -- checked its LIVE deployed unit rather
# than trust memory of it, and confirmed the source here has none either. Caught the hard
# way: `systemd-analyze verify` refuses Restart=always/on-success on a Type=oneshot service
# outright ("isn't allowed"), so an earlier version of this unit with that combination
# would never have started at all. codex-rc@'s actual resilience comes from the nightly
# agent-update.timer calling `systemctl restart` explicitly, which works on a oneshot unit
# regardless of Restart= -- that already covers this unit too, so nothing else is needed.
#
# No ExecStop either: there is no "stop remote control" operation to run here the way
# codex has one. Killing the tmux server on stop would end every OTHER session in it too,
# including ones opened by hand over SSH -- exactly the collision this unification is
# meant to avoid, not reintroduce on the stop path. `systemctl stop` just marks the unit
# inactive; the tmux session and claude process are untouched and still reachable.

[Install]
WantedBy=multi-user.target
UNIT

# Codex's remote control is a real daemon rather than a TUI, so it needs no pty and no
# tmux. It is NOT Type=forking though: codex backgrounds the daemon itself (pid backend,
# own socket under ~/.codex/app-server-control) and the CLI returns immediately, so
# systemd has no forked child to adopt and marks the unit failed while the daemon happily
# runs. oneshot + RemainAfterExit matches what actually happens.
#
# Success is asserted against `--json` rather than the exit status. The text output prints
# "the connection is errored" and exits non-zero while it is still establishing, even
# though it goes on to connect -- only the JSON reports the settled truth.
#
# Uses the standalone binary explicitly: `codex remote-control` refuses to run against the
# npm/system install, and $PATH is not dependable inside a unit.
${local.codex_seed_thread_install}
# A Codex thread in every folder agents-start opened a window for (its list:
# ~/.local/state/agents-start/dirs), so each shows up in the Codex app. Enabled by
# agents-enable for local.nextjs_codex_seed_users only. Folders that already have a thread are
# only checked.
cat > /etc/systemd/system/codex-seed@.service <<'UNIT'
[Unit]
Description=Seed a Codex thread for each folder agents-start opened for %i
After=claude-rc@%i.service codex-rc@%i.service network-online.target
Wants=network-online.target

[Service]
Type=oneshot
RemainAfterExit=yes
User=%i
Environment=HOME=/home/%i
WorkingDirectory=/home/%i
ExecCondition=/bin/sh -c 'test -s /home/%i/.local/state/agents-start/dirs && /home/%i/.local/bin/codex login status >/dev/null 2>&1'
ExecStart=/usr/local/bin/codex-seed-thread --from /home/%i/.local/state/agents-start/dirs
Environment=CODEX_BIN=/home/%i/.local/bin/codex
TimeoutStartSec=1800

[Install]
WantedBy=multi-user.target
UNIT

cat > /etc/systemd/system/codex-rc@.service <<'UNIT'
[Unit]
Description=Codex app-server daemon with remote control for %i
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
RemainAfterExit=yes
User=%i
Environment=HOME=/home/%i
WorkingDirectory=/home/%i
# No -c overrides here on purpose. `remote-control start` DISCARDS them: only the bare
# foreground `codex remote-control` forwards root config overrides. And even if it did
# forward them they would lose -- the ChatGPT client sends approvalPolicy and sandbox with
# each thread/start, and codex merges them as
#   sandbox_mode_override.or(self.sandbox_mode)
# i.e. client beats config.toml (SessionFlags layer 30 > user config layer 20). Verified
# on this box: a session rollout recorded approval_policy="on-request" and
# sandbox_policy=workspace-write while config.toml said never/danger-full-access.
# The approval mode is the app's to choose; nothing host-side can outrank it.
ExecStart=/bin/sh -c 'cd "$(/usr/local/bin/agent-dir %i)" || cd /home/%i; CX="/home/%i/.local/bin/codex"; "$CX" remote-control start >/dev/null 2>&1 || true; for i in 1 2 3 4 5; do "$CX" remote-control start --json 2>/dev/null | grep -q "\\"status\\":\\"connected\\"" && exit 0; sleep 5; done; exit 1'
ExecStop=-/home/%i/.local/bin/codex remote-control stop

[Install]
WantedBy=multi-user.target
UNIT

systemctl daemon-reload
systemctl enable --now agents-enable.timer >/dev/null 2>&1 || true

# Everything that writes /var/lib/ndev (registries, env files, drop-ins) holds the lock that
# ndev-register and ndev-prune take, so a user publishing during a setup run cannot interleave
# with it. The helpers called inside inherit the held lock as fd 9 and reuse it (see
# ndev-prune) instead of waiting on this script. Released between the two stretches, so a
# publish is not held up by the user setup in between.
ndev_lock() {
  exec 9>/var/lib/ndev/.lock
  # Never go on without it: that is exactly the interleaving the lock exists to prevent.
  # Exit 75 (EX_TEMPFAIL) is the one code setup-sync treats as "not applied": it leaves the
  # etag unrecorded, so the whole script runs again in 10 minutes.
  flock -w 900 9 || { echo "ERROR: /var/lib/ndev/.lock still held after 15 min; stopping setup, setup-sync will retry"; exit 75; }
}
ndev_unlock() { flock -u 9; exec 9>&-; }
ndev_lock

# Split the old single shared registry into one per zone. Without this the per-zone config
# is rebuilt from a registry that does not exist yet, so every already-published hostname
# silently drops to the 404 catch-all: the site stays reachable through Access and then
# 404s, which looks like the app broke rather than the routing.
if [ -f /var/lib/ndev/registry ]; then
  while IFS=$'\t' read -r h p who dir; do
    [ -n "$h" ] || continue
    z=$(/usr/local/bin/ndev-zone "$who")
    [ -n "$z" ] || { echo "migrate: skipping $h -- $who has no zone"; continue; }
    printf '%s\t%s\t%s\t%s\n' "$h" "$p" "$who" "$dir" >> "/var/lib/ndev/registry-$z"
  done < /var/lib/ndev/registry
  for f in /var/lib/ndev/registry-*; do [ -f "$f" ] && sort -u "$f" -o "$f"; done
  mv /var/lib/ndev/registry /var/lib/ndev/registry.migrated
  echo "migrated shared ndev registry into per-zone registries"
fi

# Migrate legacy /var/lib/ndev/$USER.env into instances/$USER.env (multi-instance layout).
# Idempotent: skips when the per-instance file already exists.
mkdir -p /var/lib/ndev/instances
for u in ${join(" ", local.nextjs_users)}; do
  legacy="/var/lib/ndev/$u.env"
  dest="/var/lib/ndev/instances/$u.env"
  [ -s "$legacy" ] || continue
  if [ ! -s "$dest" ]; then
    # Subshell so HOST/PORT/DIR from the legacy file do not leak into this script
    # (set -u would then trip on a later user whose legacy file is missing a key).
    bash -c 'set -euo pipefail; . "$1"; printf "HOST=%s\\nPORT=%s\\nDIR=%s\\nWHO=%s\\n" "$HOST" "$PORT" "$DIR" "$2" > "$3"' \
      bash "$legacy" "$u" "$dest"
    echo "migrated $legacy -> $dest"
  fi
  # Ensure User= drop-in exists for the primary label (harmless if User=%i already matches).
  DROP_DIR="/etc/systemd/system/ndev@$u.service.d"
  mkdir -p "$DROP_DIR"
  cat > "$DROP_DIR/user.conf" <<EOF
[Service]
User=$u
Group=$u
WorkingDirectory=/home/$u
Environment=HOME=/home/$u
EOF
done

# Unpublish projects whose directory was deleted, before the ingress rebuild below and
# before the re-enable loop further down, so neither brings a dead one back. The timer
# repeats it nightly between setup runs.
/usr/local/bin/ndev-prune || echo "WARNING: ndev-prune did not finish cleanly"
systemctl enable --now ndev-prune.timer >/dev/null 2>&1 || echo "WARNING: ndev-prune.timer not enabled"

# Build each zone's ingress from its registry. Also the reason a fresh box has a working
# tunnel service before anyone runs `ndev`: with no registry it writes the 404 catch-all.
# Pinned routes (local.nextjs_pinned_routes). Appended to the zone's registry before the
# rebuild below, so they are part of the first ingress this boot writes. Idempotent, and a
# row someone removed by hand comes back on the next boot, which is the point of pinning.
pin_route() {
  local zone="$1" host="$2" port="$3" who="$4" dir="$5" reg="/var/lib/ndev/registry-$1"
  case "$host" in *".$zone") ;; *) echo "pin: $host is not under $zone, skipping"; return 0 ;; esac
  touch "$reg"
  grep -v -P "^\Q$host\E\t" "$reg" > "$reg.new" || true
  # A pinned route follows its checkout: once the directory is gone, drop the row instead of
  # routing the alias to a port nothing listens on (ndev-prune removes it the same way).
  if [ -d "$dir" ]; then
    printf '%s\t%s\t%s\t%s\n' "$host" "$port" "$who" "$dir" >> "$reg.new"
  else
    echo "pin: not routing $host, $dir is gone"
  fi
  sort -u "$reg.new" > "$reg" && rm -f "$reg.new"
}
${local.nextjs_pinned_rows}

${local.nextjs_zone_rebuild}
ndev_unlock

# Templated per zone: cloudflared serves ONE tunnel per process, so two zones means two
# services. cloudflared@cc-games.dev and cloudflared@dolphin-labs.dev fail and restart
# independently -- which is the point of separate tunnels in the first place.
cat > /etc/systemd/system/cloudflared@.service <<'SVC'
[Unit]
Description=Cloudflare Tunnel for %i
After=network-online.target
Wants=network-online.target

[Service]
Type=notify
ExecStart=/usr/bin/cloudflared --config /etc/cloudflared/config-%i.yml --no-autoupdate tunnel run
# Local ingress is read on startup. No ExecReload: cloudflared does not handle SIGHUP.
# ndev restarts only the changed zone; existing connections briefly disconnect.
Restart=always
RestartSec=5
User=root

[Install]
WantedBy=multi-user.target
SVC
systemctl daemon-reload
${local.nextjs_zone_enable}
# The old un-templated unit is superseded by cloudflared@<zone>; stop it so two processes
# do not both claim the cc-games tunnel (cloudflared allows it and the traffic splits).
# Tested with [ -f ] rather than `list-unit-files | grep -q`: this script runs under
# `set -o pipefail`, and grep -q exits at the first match, which kills systemctl with
# SIGPIPE. The pipeline then reports 141 and the branch is skipped BECAUSE it matched.
if [ -f /etc/systemd/system/cloudflared.service ]; then
  systemctl disable --now cloudflared 2>/dev/null || true
  rm -f /etc/systemd/system/cloudflared.service
  systemctl daemon-reload
fi

# ---------------------------------------------------------------- ndev
cat > /usr/local/bin/ndev <<'NDEV'
#!/bin/bash
# ndev [name] -- start `next dev` in this project and expose it under your zone.
#
# Defaults:
#   - primary checkout (e.g. ~/dolphin-labs/web) -> https://$USER.<zone>
#   - worktree under ~/worktrees/<slug>/... or ~/<repo>/.claude/worktrees/<slug>/...
#     -> https://$USER-<slug>.<zone>
# Explicit arg becomes $USER-<arg> unless it is already $USER or $USER-*.
# Hostnames must stay $USER or $USER-* under the account's zone (no bare unrelated names).
#
# Multiple labels for one user stay up concurrently (ndev@ejc3 and ndev@ejc3-foo).
#
# The port is derived from the hostname, so restarting gives you the same port and the
# tunnel mapping stays valid. Binds 127.0.0.1 only -- the box has no inbound web ports;
# the tunnel is the sole path in, and Cloudflare Access gates it (Google for cc-games,
# GitHub for dolphin-labs).
set -euo pipefail
DOMAIN=$(/usr/local/bin/ndev-zone "$USER")
[ -n "$DOMAIN" ] || { echo "no publishing zone for $USER -- add them to nextjs_user_zone" >&2; exit 1; }

sanitize() {
  printf '%s' "$1" | tr -c 'a-zA-Z0-9-' '-' | tr 'A-Z' 'a-z' | sed 's/^-*//;s/-*$//'
}

HERE=$(pwd -P 2>/dev/null || pwd)
if [ -n "$${1:-}" ]; then
  ARG=$(sanitize "$1")
  [ -n "$ARG" ] || { echo "usage: ndev [name]" >&2; exit 1; }
  case "$ARG" in
    "$USER"|"$USER"-*) LABEL="$ARG" ;;
    *) LABEL="$USER-$ARG" ;;
  esac
else
  LABEL=""
  case "$HERE" in
    "/home/$USER/worktrees/"*)
      SLUG="$${HERE#/home/$USER/worktrees/}"
      SLUG="$${SLUG%%/*}"
      LABEL="$USER-$(sanitize "$SLUG")"
      ;;
    *)
      # e.g. /home/ejc3/dolphin-labs/.claude/worktrees/<slug>/web
      SLUG=$(printf '%s' "$HERE" | sed -n "s|^/home/$USER/[^/]*/\\.claude/worktrees/\\([^/]*\\).*|\\1|p")
      if [ -n "$SLUG" ]; then
        LABEL="$USER-$(sanitize "$SLUG")"
      fi
      ;;
  esac
  [ -n "$LABEL" ] || LABEL="$USER"
fi

HOST="$LABEL.$DOMAIN"
# Belt-and-suspenders with ndev-register's check.
case "$LABEL" in
  "$USER"|"$USER"-*) ;;
  *) echo "refusing: hostname must be $USER.$DOMAIN or $USER-<slug>.$DOMAIN" >&2; exit 1 ;;
esac
PORT=$(( 3100 + ( $(printf '%s' "$HOST" | cksum | awk '{print $1}') % 800 ) ))

[ -f package.json ] || { echo "no package.json here -- run ndev inside a Next.js project" >&2; exit 1; }

# Hand the project to systemd rather than running it in this terminal. Publishing and
# making it durable are then the same action -- there is no way to end up with a URL
# registered in the tunnel but nothing set to restart behind it, which is exactly the
# state a spot interruption left this box in before.
sudo /usr/local/bin/ndev-register "$HOST" "$PORT" "$USER" "$(pwd)"
echo ""
echo "  https://$HOST   (port $PORT)"
echo "  sign in when prompted -- Cloudflare Access gates every hostname"
echo ""
echo "  it keeps running after you log out, and comes back by itself if the box reboots."
echo "    logs:    journalctl -u ndev@$LABEL -f"
echo "    restart: systemctl restart ndev@$LABEL"
echo "    stop:    systemctl stop ndev@$LABEL"
echo ""
NDEV
chmod 755 /usr/local/bin/ndev

# ---------------------------------------------------------------- users
# One Unix account each, so GitHub logins, dotfiles and projects stay separate.
FCVM_KEY=$(cat /home/ubuntu/.ssh/authorized_keys 2>/dev/null | head -1)
for u in ${join(" ", local.nextjs_users)}; do
  if ! id "$u" >/dev/null 2>&1; then
    useradd -m -s /bin/bash "$u"
  fi
  install -d -m 700 -o "$u" -g "$u" "/home/$u/.ssh"
  if [ -n "$FCVM_KEY" ]; then
    grep -qxF "$FCVM_KEY" "/home/$u/.ssh/authorized_keys" 2>/dev/null || \
      echo "$FCVM_KEY" >> "/home/$u/.ssh/authorized_keys"
  fi
  chown "$u:$u" "/home/$u/.ssh/authorized_keys" 2>/dev/null || true
  chmod 600 "/home/$u/.ssh/authorized_keys" 2>/dev/null || true

  # The account owner's declared keys. Appended, never replacing the file: a user may have
  # added keys by hand and this must not take their access away.
  while IFS='|' read -r ku kk; do
    [ -n "$ku" ] || continue
    [ "$ku" = "$u" ] || continue
    grep -qxF "$kk" "/home/$u/.ssh/authorized_keys" 2>/dev/null || \
      echo "$kk" >> "/home/$u/.ssh/authorized_keys"
    chown "$u:$u" "/home/$u/.ssh/authorized_keys" 2>/dev/null || true
    chmod 600 "/home/$u/.ssh/authorized_keys" 2>/dev/null || true
  done <<'USERKEYS'
${join("\n", local.nextjs_user_key_lines)}
USERKEYS

  # Retire superseded keys. Without this a rotated key stays authorized forever, because
  # the append above has no way to know a line is obsolete. Matched with grep -vxF on the
  # exact line, so a key someone added by hand is never touched -- only the specific
  # strings listed in nextjs_retired_user_keys.
  #
  # Fed in as DATA through one join(), not with a terraform for-directive. A directive
  # with the ~ trim markers strips the newline on both sides and welds the generated
  # statement onto the previous line; that produced a broken setup script once already in
  # this file. One interpolation of a newline-separated list cannot do that, and it
  # degrades cleanly to a no-op when the list is empty.
  #
  # (Note for whoever edits this next: do not write a directive's literal syntax in a
  # comment here either. This heredoc is a TEMPLATE, so terraform parses the directive
  # inside the comment and fails with "Invalid 'for' directive". That happened writing
  # this very block.)
  while IFS= read -r rk; do
    [ -n "$rk" ] || continue
    grep -qxF "$rk" "/home/$u/.ssh/authorized_keys" 2>/dev/null || continue
    grep -vxF "$rk" "/home/$u/.ssh/authorized_keys" > "/home/$u/.ssh/authorized_keys.tmp" && \
      mv "/home/$u/.ssh/authorized_keys.tmp" "/home/$u/.ssh/authorized_keys"
    chown "$u:$u" "/home/$u/.ssh/authorized_keys" 2>/dev/null || true
    chmod 600 "/home/$u/.ssh/authorized_keys" 2>/dev/null || true
    echo "removed retired key from $u"
  done <<'RETIREDKEYS'
${join("\n", local.nextjs_retired_user_keys)}
RETIREDKEYS

  # FULL passwordless sudo, deliberately.
  #
  # This box IS the sandbox: it holds nothing but these projects, exposes no inbound web
  # ports, and its IAM role can read exactly one S3 object and two secrets. There is
  # nothing here worth protecting the kids from, and no credential they could reach that
  # they do not already own.
  #
  # The earlier version allowed only ndev-register plus their own three systemd units.
  # That looked tidy and cost real work: `sudo npx playwright install-deps` failed, so
  # Chromium could not launch, and an agent working in their account hits a wall it cannot
  # explain or escape. Every such wall becomes a support request rather than a safeguard.
  #
  # The protections that actually matter are elsewhere and unaffected: Cloudflare Access
  # still gates every URL, the instance still has no inbound web ports, and the jumpbox
  # key is no longer on any dev server.
  printf '%s ALL=(ALL) NOPASSWD: ALL\n' "$u" > "/etc/sudoers.d/ndev-$u.new"
  if visudo -cf "/etc/sudoers.d/ndev-$u.new" >/dev/null 2>&1; then
    mv "/etc/sudoers.d/ndev-$u.new" "/etc/sudoers.d/ndev-$u"
    chmod 440 "/etc/sudoers.d/ndev-$u"
  else
    rm -f "/etc/sudoers.d/ndev-$u.new"
    echo "WARNING: sudoers for $u failed validation; leaving previous file in place"
  fi

  # Read your own service's logs without sudo. These accounts already have full root, so
  # this grants no new reach -- it removes a sudo from `journalctl -u ndev@$USER -f`, which
  # people run twenty times a day while chasing a broken page.
  usermod -aG systemd-journal "$u" 2>/dev/null || true

  # Let their user services and tmux survive logout / start without a login session.
  loginctl enable-linger "$u" 2>/dev/null || true

  # Bring back the agents on every boot. Guarded on credentials existing: on a fresh box
  # nobody has logged in to Claude or Codex yet, and enabling the units then would just
  # crash-loop until someone does.
  [ -s "/home/$u/.claude/.credentials.json" ] && systemctl enable --now "claude-rc@$u.service" 2>/dev/null || true

  # `codex remote-control start` refuses to run against the system/npm codex -- it needs
  # the STANDALONE install, because the daemon self-updates app-server from a fixed path
  # (~/.codex/packages/standalone/current/codex). Without this the unit crash-loops with
  # "managed standalone Codex install not found". Per-user, since it lives under $HOME.
  # The -H and the cd are both load-bearing: the installer shells out to `find`, and if the
  # working directory is one the target user cannot read (e.g. /home/ubuntu, where this
  # script runs) it dies with "Failed to restore initial working directory" AFTER creating
  # releases/ but BEFORE creating current/ -- leaving a half-install that looks plausible.
  CODEX_STANDALONE="/home/$u/.codex/packages/standalone/current/codex"
  [ -x "$CODEX_STANDALONE" ] || sudo -u "$u" -H sh -c "cd /home/$u && curl -fsSL https://chatgpt.com/codex/install.sh | sh" >/dev/null 2>&1 || true

  # Codex's counterpart to Claude's --dangerously-skip-permissions. Deliberate: the EC2
  # instance IS the sandbox. It holds nothing but these projects, has no inbound web
  # ports, and its IAM role can read exactly one S3 object and one secret -- so a second
  # sandbox inside it buys approval prompts and no real containment. Codex's own help
  # says this mode is "intended solely for running in environments that are externally
  # sandboxed", which is this.
  #
  # Edited in place rather than appended: config.toml ends with [projects."..."] sections,
  # so a naive >> would bury these keys INSIDE a section and silently not apply. Missing
  # keys are inserted at line 1, above any section header.
  CFG="/home/$u/.codex/config.toml"
  if [ -f "$CFG" ]; then
    sed -i 's|^ *approval_policy *=.*|approval_policy = "never"|' "$CFG"
    sed -i 's|^ *sandbox_mode *=.*|sandbox_mode = "danger-full-access"|' "$CFG"
    grep -q '^approval_policy' "$CFG" || sed -i '1i approval_policy = "never"' "$CFG"
    grep -q '^sandbox_mode' "$CFG" || sed -i '1i sandbox_mode = "danger-full-access"' "$CFG"
  else
    install -d -o "$u" -g "$u" -m 700 "/home/$u/.codex"
    printf 'approval_policy = "never"\nsandbox_mode = "danger-full-access"\n' > "$CFG"
  fi
  # Pre-trust the published project so it never stops to ask on first use.
  PDIR=$(/usr/local/bin/agent-dir "$u" 2>/dev/null || echo "/home/$u")
  grep -qF "[projects.\"$PDIR\"]" "$CFG" 2>/dev/null || \
    printf '\n[projects."%s"]\ntrust_level = "trusted"\n' "$PDIR" >> "$CFG"

  # Guidance for remote-control sessions. ~/Documents/Codex is the parent of every
  # session's scratch dir (~/Documents/Codex/<date>/<task-name>), and codex reads AGENTS.md
  # by walking UP from its cwd -- so this reaches sessions the host cannot otherwise
  # configure. It is the only lever over app-created sessions besides writable_roots.
  install -d -o "$u" -g "$u" -m 755 "/home/$u/Documents/Codex"
  /usr/local/bin/kid-agents-refresh "$u" || echo "WARNING: AGENTS.md generation failed for $u"
  cat > "/home/$u/Documents/Codex/AGENTS.md.static" <<AGENTSMD
# Read this first

You have been started in an empty scratch folder under Documents/Codex/<date>/<task>/.
That folder is NOT the project.

The project is a Next.js app at:

    $PDIR

Work there: read, search and edit files in that directory and run commands from it. It is
a git repository, and it is writable inside your sandbox.

## The dev server is already running -- do not start one

It is a systemd service, not something you launch. It is published at
https://$u.$(/usr/local/bin/ndev-zone "$u") and listens on 127.0.0.1 only.

**Your sandbox has no network access, so \`curl http://localhost:...\` WILL FAIL even
though the server is running fine.** A failed curl does not mean the server is down. Do
not conclude that it stopped, and do not start your own \`next dev\` -- two servers on one
port just breaks the site.

To check on it, use these instead. They need no network:

    systemctl is-active ndev@$u          # "active" means it is up
    journalctl -u ndev@$u -n 50          # recent output, including compile errors
    sudo systemctl restart ndev@$u       # pick up a change that needs a restart

Next.js hot-reloads on save, so most edits need no restart at all.
AGENTSMD
  chown "$u:$u" "/home/$u/Documents/Codex/AGENTS.md"

  # THIS is what actually stops the endless "Always approve" prompts.
  #
  # The ChatGPT app sends sandbox="workspace-write" per session and that beats
  # sandbox_mode here -- the client always wins. But it sends the MODE, not the roots:
  # in workspace-write the writable set is the session cwd PLUS whatever config lists.
  # Remote-control sessions start in a throwaway ~/Documents/Codex/<date>/<task>/ dir, so
  # without this every single edit to the actual project is outside the sandbox and
  # escalates for approval.
  #
  # Appending a new [table] header is safe -- unlike bare keys, it cannot be swallowed by
  # a preceding [projects."..."] section.
  if ! grep -q '^\[sandbox_workspace_write\]' "$CFG" 2>/dev/null; then
    printf '\n[sandbox_workspace_write]\nwritable_roots = ["%s"]\nnetwork_access = true\n' "$PDIR" >> "$CFG"
  fi
  chown "$u:$u" "$CFG" 2>/dev/null || true
  { [ -s "/home/$u/.codex/auth.json" ] && [ -x "$CODEX_STANDALONE" ]; } && systemctl enable --now "codex-rc@$u.service" 2>/dev/null || true
  # Re-enable previously published projects (per-instance env files).
  ndev_lock
  for envf in /var/lib/ndev/instances/*.env; do
    [ -s "$envf" ] || continue
    # shellcheck disable=SC1090
    WHO_LINE=$(grep -E '^WHO=' "$envf" | head -1 | cut -d= -f2- || true)
    [ "$WHO_LINE" = "$u" ] || continue
    # ndev-prune ran above and removed dead projects; never re-enable one it missed.
    DIR_LINE=$(sed -n 's/^DIR=//p' "$envf" | head -1)
    [ -n "$DIR_LINE" ] && [ -d "$DIR_LINE" ] || { echo "not re-enabling $envf: DIR '$DIR_LINE' is gone"; continue; }
    label=$(basename "$envf" .env)
    DROP_DIR="/etc/systemd/system/ndev@$label.service.d"
    mkdir -p "$DROP_DIR"
    cat > "$DROP_DIR/user.conf" <<EOF
[Service]
User=$u
Group=$u
WorkingDirectory=/home/$u
Environment=HOME=/home/$u
EOF
    systemctl enable --now "ndev@$label.service" 2>/dev/null || true
  done
  # Legacy single-file layout until migrated below.
  if [ -s "/var/lib/ndev/$u.env" ] && [ ! -s "/var/lib/ndev/instances/$u.env" ] &&
     [ -d "$(sed -n 's/^DIR=//p' "/var/lib/ndev/$u.env" | head -1)" ]; then
    systemctl enable --now "ndev@$u.service" 2>/dev/null || true
  fi
  ndev_unlock
done

# ---------------------------------------------------------------- nightly agent update
# Keeps Claude and Codex current and bounces the units so the new binaries are actually in
# use -- an updated package does nothing while the old process is still running.
#
# Scheduled at 08:00 UTC (01:00 Pacific) because restarting claude-rc kills whatever
# conversation is open in it. RandomizedDelaySec spreads it so both kids' agents are not
# torn down in the same second. Persistent=true means a box that was off overnight catches
# up on the next boot rather than skipping a week of updates.
cat > /usr/local/bin/agent-update <<'AGENTUPD'
#!/bin/bash
# Update Claude Code, Codex and Vercel, then restart the agent services.
set -uo pipefail
export DEBIAN_FRONTEND=noninteractive
echo "=== agent-update $(date -u '+%F %T UTC') ==="

# claude updates itself now that it is a native per-user install, so there is nothing to
# npm-install here. Re-run the installer per account: it is a no-op when current, and it
# repairs an account whose copy went missing.
for u in ${join(" ", local.nextjs_users)} ubuntu; do
  id -u "$u" >/dev/null 2>&1 || continue
  BEFORE=$(sudo -u "$u" -H bash -lc 'claude --version 2>/dev/null | head -1')
  sudo -u "$u" -H bash -c '[ -x "$HOME/.local/bin/claude" ] || curl -fsSL https://claude.ai/install.sh | bash' >/dev/null 2>&1 || true
  AFTER=$(sudo -u "$u" -H bash -lc 'claude --version 2>/dev/null | head -1')
  echo "claude[$u]: $${BEFORE:-none} -> $${AFTER:-none}"
done
npm install -g vercel >/dev/null 2>&1 || echo "WARNING: vercel update failed"


for u in ${join(" ", local.nextjs_users)}; do
  id "$u" >/dev/null 2>&1 || continue
  # Codex ships its own installer and self-updates the standalone bundle; re-running it is
  # the supported refresh. Must run AS the user from a directory they can read -- from
  # elsewhere it dies in `find` after creating releases/ but before current/.
  if [ -s "/home/$u/.codex/auth.json" ]; then
    B=$(sudo -u "$u" -H /home/$u/.local/bin/codex --version 2>/dev/null | head -1)
    sudo -u "$u" -H sh -c "cd /home/$u && curl -fsSL https://chatgpt.com/codex/install.sh | sh" >/dev/null 2>&1 \
      || echo "WARNING: codex update failed for $u"
    echo "codex[$u]: $${B:-none} -> $(sudo -u "$u" -H /home/$u/.local/bin/codex --version 2>/dev/null | head -1)"
  fi
  # Refresh the project list too, so a repo added during the day shows up.
  /usr/local/bin/kid-agents-refresh "$u" 2>&1 | sed "s/^/agents-md[$u]: /"
done

# A restart kills everything in the unit's cgroup (KillMode=control-group): the agent, its
# tmux server and every background job it started -- on 2026-09-20 that wiped a multi-hour
# build with nine running workflows. So do not restart a service whose user has a session
# that wrote to its transcript recently; the update is already installed and takes effect on
# that session's next start. Tune with AGENT_UPDATE_IDLE_MIN (minutes of silence that count
# as idle, default 60).
IDLE_MIN="$${AGENT_UPDATE_IDLE_MIN:-60}"
case "$IDLE_MIN" in ''|*[!0-9]*) echo "WARNING: AGENT_UPDATE_IDLE_MIN=$IDLE_MIN is not a number, using 60"; IDLE_MIN=60 ;; esac
recent_session() {  # recent_session <user> <claude-rc|codex-rc> -> prints one recently written session file, exit 0 if any
  local u="$1" dir
  case "$2" in
    claude-rc) dir="/home/$u/.claude/projects" ;;
    codex-rc)  dir="/home/$u/.codex/sessions" ;;
    *) return 1 ;;
  esac
  [ -d "$dir" ] || return 1
  local hit
  hit=$(find "$dir" -type f \( -name '*.jsonl' -o -name '*.json' \) -mmin "-$IDLE_MIN" -print -quit 2>/dev/null)
  [ -n "$hit" ] && { echo "$hit"; return 0; }
  return 1
}

for u in ${join(" ", local.nextjs_users)}; do
  id "$u" >/dev/null 2>&1 || continue
  for s in claude-rc codex-rc; do
    systemctl is-enabled "$s@$u" >/dev/null 2>&1 || continue
    if active=$(recent_session "$u" "$s"); then
      echo "SKIPPED restart of $s@$u: a session was active in the last $${IDLE_MIN} min ($active)"
      continue
    fi
    systemctl restart "$s@$u" && echo "restarted $s@$u"
  done
done

# ndev is deliberately NOT restarted: nothing here changes Next.js, and bouncing it would
# drop the live site for no reason.
echo "=== done ==="
AGENTUPD
chmod 755 /usr/local/bin/agent-update

cat > /etc/systemd/system/agent-update.service <<'UNIT'
[Unit]
Description=Update Claude/Codex and restart the agent services
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/bin/agent-update
UNIT

cat > /etc/systemd/system/agent-update.timer <<'UNIT'
[Unit]
Description=Nightly Claude/Codex update

[Timer]
OnCalendar=*-*-* 08:00:00 UTC
RandomizedDelaySec=900
Persistent=true

[Install]
WantedBy=timers.target
UNIT
systemctl daemon-reload
systemctl enable --now agent-update.timer >/dev/null 2>&1 || true

# ---------------------------------------------------------------- swap
# 8GB is comfortable for two kids, but each `next dev` compile spikes hard and there are
# now six long-lived node processes (2x next, 2x claude, 2x codex). A swapfile costs
# nothing on a 50GB volume and turns a would-be OOM kill into a slow moment.
# Same pipefail/SIGPIPE trap as above; command substitution has no pipeline to poison.
if [ -z "$(swapon --show=NAME --noheadings)" ]; then
  fallocate -l 4G /swapfile && chmod 600 /swapfile && mkswap /swapfile >/dev/null && swapon /swapfile
  grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

# ---------------------------------------------------------------- earlyoom
# A runaway must be killed, not page the box to death. On 2026-10-10 memory ran out, the kernel never OOM-killed anything
# (the swapfile kept it "alive"), and the box paged with its root volume pinned at the 125 MB/s gp3 cap until ssh and both
# tunnels stopped answering for everyone, 25 minutes, until a person rebooted it. earlyoom kills the biggest offender at
# 4% available memory (SIGKILL at 2%), as on the metal boxes (their boot hardening in dev-user-data.tf). Unlike them this box
# has swap, and earlyoom acts only when memory AND free swap are both under their minimums, so `-s 100,100` makes memory
# alone decide: paging is the failure here, not the last resort. A Next dev server is preferred (2026-10-01: two of them
# grew to ~11.6 GB each), and its ndev@ unit restarts it; what keeps the box reachable is never a candidate. earlyoom matches
# /proc/PID/comm, which the kernel cuts to 15 characters, so a longer name is written as its first 15 (systemd-journal,
# amazon-ssm-agen, ssm-agent-worke, amazon-cloudwat). A failed install or start is not a success: setup-sync's health gate
# below checks earlyoom.service, so the etag is not recorded and the next run retries.
apt-get install -y earlyoom || echo "WARNING: earlyoom did not install; setup-sync will retry"
cat > /etc/default/earlyoom << 'EARLYOOM'
# Managed by terraform (nextjs-user-data.tf): do not edit by hand.
EARLYOOM_ARGS="-r 3600 -m 4,2 -s 100,100 -p --avoid '(^|/)(systemd|systemd-journal|sshd|dbus-daemon|cloudflared|tmux|tmux-scroll|amazon-ssm-agen|ssm-agent-worke|snapd|earlyoom|amazon-cloudwat)$' --prefer '^next-server|(^|/)(chrome|chromium|vitest)$'"
EARLYOOM
systemctl enable earlyoom.service >/dev/null 2>&1 || echo "WARNING: earlyoom not enabled; setup-sync will retry"
systemctl restart earlyoom.service || echo "WARNING: earlyoom did not start; setup-sync will retry"

# ---------------------------------------------------------------- per-user shell env
# t-claude, atuin, starship, fzf, zsh plugins and the native-scrollback tmux.conf --
# identical for every account. This is local.user_shell_env, the SAME body the other dev
# boxes run for ubuntu, so there is one definition of "our shell" and no duplication.
# tmux and claude are installed once, system-wide, below.
if ! command -v tmux >/dev/null 2>&1 || ! /usr/local/bin/tmux -V 2>/dev/null | grep -q "3\.[6-9]"; then
  TARCH=$(uname -m)
  if curl -fsSL --retry 3 "https://github.com/ejc3/tmux/releases/download/binaries-3.x/tmux-$TARCH.tar.gz" -o /tmp/tmux.tgz && [ -s /tmp/tmux.tgz ]; then
    tar xzf /tmp/tmux.tgz -C /tmp && install -m 755 /tmp/tmux /usr/local/bin/tmux && rm -f /tmp/tmux.tgz /tmp/tmux
  else
    apt-get install -y tmux || true
  fi
fi
# claw-master (claw-master until 2026-10-11), the CLIENT side. The shared server (claw-master-server.tf) holds the
# Claude subscription logins; an account here reaches it with `claw-master connect`, authenticating with its own client
# certificate (scripts/claw-master-enroll.sh NAME --ssh HOST --as USER). This box holds no subscription login for it and
# the binary needs nothing from AWS. ONE pin with the server (local.claw_master_tag and its sha256), so the
# client and the server are always the same build. Installing it changes nothing for a running session.
CM_TAG="${local.claw_master_tag}"
CM_SHA="${local.claw_master_sha256_aarch64}"
if [ "$(uname -m)" != aarch64 ]; then
  echo "WARNING: no pinned claw-master build for $(uname -m); keeping any installed copy"
elif [ "$(sha256sum /usr/local/bin/claw-master 2>/dev/null | cut -d' ' -f1)" = "$CM_SHA" ]; then
  : # already the pinned build
else
  CMTMP=$(mktemp -d)
  if curl -fsSL --retry 3 "https://github.com/ejc3/CLIProxyAPI/releases/download/$CM_TAG/claw-master-linux-arm64" -o "$CMTMP/claw-master" \
     && echo "$CM_SHA  $CMTMP/claw-master" | sha256sum -c --quiet - ; then
    # Install under a temporary name, then rename: a running binary cannot be overwritten in place.
    install -m 0755 "$CMTMP/claw-master" /usr/local/bin/claw-master.new && mv -f /usr/local/bin/claw-master.new /usr/local/bin/claw-master
  else
    echo "WARNING: could not download the pinned claw-master, or it did not match its sha256 (keeping any installed copy)"
  fi
  rm -rf "$CMTMP"
fi
# The name before the rename stays as a link to the same binary, and it is the name t-claude runs (TCLAUDE_CLAUDE_MASTER
# below): t-claude finds a window's running agent by a process name starting with "claude", which claw-master is not.
if [ -x /usr/local/bin/claw-master ] && [ "$(readlink /usr/local/bin/claude-master)" != claw-master ]; then
  ln -sfn claw-master /usr/local/bin/claude-master.new && mv -Tf /usr/local/bin/claude-master.new /usr/local/bin/claude-master
fi

# Route Claude through the shared pool, for an account that has been ENROLLED. t-claude reads
# TCLAUDE_INFERENCE_SERVER at launch and runs `claw-master connect` (the link to claw-master) instead of plain claude (keeping
# --continue, --remote-control and the hooks). /etc/zsh/zshenv is read by every zsh, including the `zsh -c`
# inside agents-start, so the unattended launchers and a person's terminal behave the same. The variable is
# set ONLY when the client binary is installed and the account's own client certificate is readable: no certificate (or no binary), no change, and enrolling an
# account (scripts/claw-master-enroll.sh NAME --ssh HOST --as USER) is what switches it. The block between
# the markers is rewritten on every run and nothing else in the file is touched.
ZE=/etc/zsh/zshenv
if [ -f "$ZE" ]; then
  sed -i '/^# >>> claude-master (managed by nextjs-user-data.tf) >>>$/,/^# <<< claude-master <<<$/d' "$ZE"
  cat >> "$ZE" <<'CMZSHENV'
# >>> claude-master (managed by nextjs-user-data.tf) >>>
if [ -x /usr/local/bin/claude-master ] && [ -r "$HOME/.config/claude-master/client.pem" ]; then
  export TCLAUDE_INFERENCE_SERVER="${local.claw_master_server_ip}:${local.claw_master_server_port}"
  export TCLAUDE_CLAUDE_MASTER=/usr/local/bin/claude-master
fi
# <<< claude-master <<<
CMZSHENV
fi

# The scroll-native tmux, installed BESIDE the normal one as tmux-scroll rather than over it.
#
# Claude's conversation only reaches the terminal's own scrollback (swipe-to-scroll on a
# phone) if tmux hands the scrolled-off lines to the terminal instead of repainting a region.
# The scroll-native branch adds `scroll-replay` for exactly that; a stock tmux loses those
# lines on any big scroll. t-claude looks for this binary by name and checks it really is the
# patched build (it greps it for `scroll-replay`), so the name and the check matter more than
# the version string.
#
# BESIDE, not over: replacing /usr/local/bin/tmux cannot change the RUNNING server -- a tmux
# server keeps the binary it started with -- so it would leave every box one restart away from
# a version its sessions never asked for. A separate name lets t-claude pick it up for the next
# server while the current one keeps running.
#
# PINNED, and upgraded when the pin moves (tmux-scroll.tf holds the release tag and sha256).
# This used to install only when the binary was missing, so the box never left its first build.
# /var/lib/tmux-scroll/sha256 records which pinned tarball is installed; a matching record and a
# genuine binary skip the download entirely.
TS_TAG="${local.tmux_scroll_tag}"
TS_SHA="${local.tmux_scroll_sha256_aarch64}"
TS_STATE=/var/lib/tmux-scroll
if [ "$(uname -m)" != aarch64 ]; then
  echo "WARNING: no pinned tmux-scroll build for $(uname -m); keeping any installed copy"
elif [ -x /usr/local/bin/tmux-scroll ] && grep -qa scroll-replay /usr/local/bin/tmux-scroll \
     && [ "$(cat "$TS_STATE/sha256" 2>/dev/null)" = "$TS_SHA" ]; then
  : # already the pinned build
else
  # Own directory per run: a fixed /tmp name would be a file another account can pre-create.
  TSTMP=$(mktemp -d)
  if curl -fsSL --retry 3 "https://github.com/ejc3/tmux/releases/download/$TS_TAG/tmux-scroll-aarch64.tar.gz" -o "$TSTMP/tmux-scroll.tgz" \
     && echo "$TS_SHA  $TSTMP/tmux-scroll.tgz" | sha256sum -c --quiet -; then
    # Prove it is the patched build and that it runs BEFORE it replaces anything: the whole
    # point of this binary is the option.
    if tar xzf "$TSTMP/tmux-scroll.tgz" -C "$TSTMP" \
       && grep -qa scroll-replay "$TSTMP/tmux-scroll" \
       && "$TSTMP/tmux-scroll" -V >/dev/null 2>&1; then
      # Rename, then install: a running binary cannot be overwritten in place ("Text file
      # busy"). A live server keeps the build it started with either way, and every build
      # from 3.7b on speaks the same client/server protocol (see tmux-scroll.tf).
      mkdir -p "$TS_STATE"
      [ -e /usr/local/bin/tmux-scroll ] && mv -f /usr/local/bin/tmux-scroll /usr/local/bin/tmux-scroll.prev
      if install -m 755 "$TSTMP/tmux-scroll" /usr/local/bin/tmux-scroll; then
        echo "$TS_SHA" > "$TS_STATE/sha256"
      else
        [ -e /usr/local/bin/tmux-scroll.prev ] && mv -f /usr/local/bin/tmux-scroll.prev /usr/local/bin/tmux-scroll
        echo "WARNING: could not install the scroll-native tmux; restored the previous copy"
      fi
    else
      echo "WARNING: scroll-native tmux failed its checks; keeping any installed copy"
    fi
  else
    echo "WARNING: could not download the pinned scroll-native tmux, or it did not match its sha256 (keeping any installed copy)"
  fi
  rm -rf "$TSTMP"
fi

# Claude Code -- the NATIVE installer, per user. See dev-user-data.tf for the full reasoning:
# npm's "latest" lagged the native channel (2.1.241 vs 2.1.246), a root-owned global install
# cannot be updated by a normal user so every start retried and failed, and having both
# installs meant systemd sessions and interactive shells resolved DIFFERENT binaries.
#
# Native installs under each user's ~/.local, which suits this box better anyway: five
# accounts, each with its own copy and its own updates, none needing sudo.
#
# Tested with [ -x ~/.local/bin/claude ], never `command -v claude` -- on a box that still
# has the npm copy, command -v succeeds, the native install gets skipped, and the uninstall
# below would then leave that account with NO claude.
for u in ${join(" ", local.nextjs_users)} ubuntu; do
  id -u "$u" >/dev/null 2>&1 || continue
  sudo -u "$u" -H bash -c '[ -x "$HOME/.local/bin/claude" ] || curl -fsSL https://claude.ai/install.sh | bash' >/dev/null 2>&1 \
    || echo "WARNING: claude native install failed for $u"
  sudo -u "$u" -H bash -c 'grep -q "HOME/.local/bin" ~/.zshrc 2>/dev/null || printf "%s\n" "export PATH=\"\$HOME/.local/bin:\$PATH\"" >> ~/.zshrc'
done
# Drop the shared npm copy only once every account has its own native one.
MISSING=0
for u in ${join(" ", local.nextjs_users)} ubuntu; do
  id -u "$u" >/dev/null 2>&1 || continue
  sudo -u "$u" -H test -x "/home/$u/.local/bin/claude" || MISSING=1
done
if [ "$MISSING" = "0" ]; then
  npm uninstall -g @anthropic-ai/claude-code >/dev/null 2>&1 || true
else
  echo "WARNING: some accounts lack a native claude -- keeping the npm copy"
fi

# Vercel CLI. The project deploys to Vercel (the git integration on CoderColton/colton-games
# builds main automatically), and both kids are members of the Pro team that owns it, so
# they can also deploy and inspect from the box directly.
#
# Only the CLI is installed here. `vercel login` is an interactive device-code flow and
# each account must authenticate as ITSELF, so it cannot be baked in -- the tokens live in
# ~/.local/share/com.vercel.cli/auth.json, which is on the persistent volume and survives
# reboots and instance replacement.
command -v vercel >/dev/null 2>&1 || npm install -g vercel >/dev/null 2>&1 || echo "WARNING: vercel install failed"

# ---------------------------------------------------------------- dev-server hops
# Runs as root (it installs into /home/ubuntu as the ubuntu user) and only touches the
# ubuntu account -- colton and connor get no key to the Firecracker boxes, and cannot read
# /home/ubuntu anyway since it is 0700.
${local.dev_hop_setup}

# ---------------------------------------------------------------- pbox
# The on-demand many-core Graviton boxes (a flavor of 32 to 192 cores), launched straight from here. No jumpbox is
# involved: this box's instance role carries the tag-scoped parallel-box-control policy
# (parallel-box-launch.tf), so `pbox up` calls ec2:RunInstances itself.
#
# BE HONEST ABOUT WHO THIS GIVES IT TO. An instance-role grant is a BOX-wide grant, and
# every account here has full passwordless sudo, so colton, connor and skevh can launch
# one exactly as ejc3 can -- no arrangement of key files changes that. What bounds it is
# the policy (only these two tagged boxes, only the dev-ebs-only role, no other instance
# reachable) and parallel-box-watchdog.tf, which terminates an idle box after 30 minutes.
# The exposure is therefore cost, not access, and it is capped.
${local.pbox_setup}

# ---------------------------------------------------------------- gbox
# The on-demand GPU test box (gpu-box.tf), for measuring the kids' browser games on a real
# GPU. Same trust shape as pbox: the instance role's tag-scoped gpu-box-control grant is
# box-wide (every account here has sudo), and what bounds it is the policy -- four small
# NVIDIA types, one tag, one template -- plus the watchdog (30 idle minutes) and the box's
# own hard lifetime. It uses the hop key below, as pbox does.
${local.gbox_setup}

${local.wbox_setup}
${local.wbox_member_setup}
${local.codex_restart_setup}

# ejc3's copy of the hop key. dev_hop_setup above installs it for `ubuntu` only, and
# /home/ubuntu is 0700 -- but `pbox up` ends by SSHing to the new box as the invoking
# user, so without this ejc3 could launch a box and then not reach it.
#
# This is convenience, NOT isolation: with full sudo on this box any account can already
# read the ubuntu copy. It is deliberately not installed for colton, connor or skevh
# because nothing they do needs it, not because it would stop them.
if [ -f /home/ubuntu/.ssh/dev_hop ] && id ejc3 >/dev/null 2>&1; then
  install -d -m 700 -o ejc3 -g ejc3 /home/ejc3/.ssh
  install -m 600 -o ejc3 -g ejc3 /home/ubuntu/.ssh/dev_hop /home/ejc3/.ssh/dev_hop
fi

# ejc3's `ssh mac` (EJ's MacBook Pro through Cloudflare Access, mac-ssh-client.tf) with ejc3's own service
# token, macbook-ssh-access-nextjs-ejc3. For ejc3 ONLY: no other account gets the alias, the proxy command
# or the pinned cloudflared. Convenience, not isolation: the token's secret is readable by nextjs-dev-role,
# so by every account here with sudo. It opens only the Access gate; the Mac still wants ejc3's own key
# (~/.ssh/to-mac, never installed by anything).
if id ejc3 >/dev/null 2>&1; then
MAC_USER=ejc3
MAC_ALIAS=mac
MAC_SECRET=macbook-ssh-access-nextjs-ejc3
${local.mac_cloudflared_install}
${local.mac_ssh_client_setup}
fi

# `ssh colton-mac` (Colton's Mac through Cloudflare Access, colton-mac-ssh.tf) for colton and ejc3 ONLY (owner,
# 2026-10-19), each with its own service token (colton-mac-ssh-access-nextjs-<account>) and its own key,
# ~/.ssh/to-colton-mac, made here as that account when missing; its public half goes on the Mac
# (scripts/mac-ssh-connector-setup.sh). Convenience, not isolation, as above: nextjs-dev-role reads both tokens.
for MAC_USER in colton ejc3; do
if id "$MAC_USER" >/dev/null 2>&1; then
MAC_ALIAS=colton-mac
MAC_SECRET="colton-mac-ssh-access-nextjs-$MAC_USER"
MAC_HOME="/home/$MAC_USER"
${local.mac_cloudflared_install}
${local.mac_ssh_client_setup}
fi
done
unset MAC_ALIAS MAC_HOME

# Private NFSv4 automount for the shared us-west-2 NVMe scratch box.
${local.io_box_client_setup}

# ---------------------------------------------------------------- codex sandbox
# Ubuntu 24.04 blocks unprivileged user namespaces via AppArmor. Codex's sandbox is bwrap,
# which needs a userns to bring up its loopback interface; it cannot, so EVERY sandboxed
# command fails and the model asks permission to run outside the sandbox instead. That is
# the "May I run ... outside the sandbox? The sandbox failed to initialize its loopback
# interface" prompt, on every single command.
#
# Verified on this host with the real bundled binary:
#   .../codex-resources/bwrap --unshare-all --ro-bind / / --proc /proc --dev /dev /bin/true
#   -> bwrap: loopback: Failed RTM_NEWADDR: Operation not permitted
#
# Do NOT test this with `unshare` -- it exits 0 here even while bwrap fails, because
# unconfined shells are exempt from the restriction. Testing unshare is what led me to the
# wrong conclusion the first time.
#
# Turning the restriction off is defensible on this box specifically: the EC2 instance IS
# the isolation boundary. It holds only these projects, exposes no inbound web ports, and
# its IAM role can read exactly one S3 object and one secret. Note this re-enables
# unprivileged userns for every process here, not just codex. 20- beats Ubuntu's own
# /usr/lib/sysctl.d/10-apparmor.conf, which is the override name Ubuntu recommends.
if [ "$(sysctl -n kernel.apparmor_restrict_unprivileged_userns 2>/dev/null)" != "0" ]; then
  echo 'kernel.apparmor_restrict_unprivileged_userns = 0' > /etc/sysctl.d/20-apparmor-userns.conf
  sysctl --system >/dev/null 2>&1 || true
  echo "userns restriction now: $(sysctl -n kernel.apparmor_restrict_unprivileged_userns 2>/dev/null)"
fi

# ---------------------------------------------------------------- eternal terminal
# So the phone can reach THIS box directly, not only via the jumpbox. The security group
# has always opened 2022, but nothing was listening: ET was never installed here, so that
# rule was open to no purpose and the only way in was plain ssh on 22.
#
# Same vendored 7.x build the other dev boxes run (ejc3/EternalTerminal, binaries-7.x),
# fetched prebuilt rather than compiled -- building ET from source takes minutes on a
# 2 vCPU box and this script runs on every boot.
if ! /usr/bin/etserver --version 2>/dev/null | grep -q "7\."; then
  # The prebuilt binaries are dynamically linked. The metal dev boxes happen to have
  # protobuf because they build it, but this box never did, so etserver died with
  # "error while loading shared libraries: libprotobuf.so.32". Install the runtime first
  # -- the version probe below correctly refuses to install a binary that cannot run, so
  # without this ET silently never appears.
  apt-get install -y libprotobuf32t64 libsodium23 >/dev/null 2>&1 || \
    apt-get install -y libprotobuf32t64 >/dev/null 2>&1 || \
    echo "WARNING: could not install ET runtime deps"
  EARCH=$(uname -m)
  if curl -fsSL --retry 3 "https://github.com/ejc3/EternalTerminal/releases/download/binaries-7.x/et-$EARCH.tar.gz" -o /tmp/et.tgz && [ -s /tmp/et.tgz ]; then
    if tar xzf /tmp/et.tgz -C /tmp && [ -s /tmp/etserver ]; then
      # Prove it runs on this box before installing over anything. Check the OUTPUT, not
      # the exit status: this build prints its version and then aborts non-zero, so
      # `if /tmp/etserver --version` silently takes the failure branch and skips the
      # install even though the binary is fine. (dev-selfupdate.tf hit the same trap.)
      chmod +x /tmp/et /tmp/etserver /tmp/etterminal 2>/dev/null
      if /tmp/etserver --version 2>&1 </dev/null | grep -q "7\."; then
        install -m 755 /tmp/et /tmp/etserver /tmp/etterminal /usr/bin/
      else
        echo "WARNING: downloaded etserver did not report a 7.x version; leaving ET uninstalled"
      fi
    fi
    rm -f /tmp/et.tgz /tmp/et /tmp/etserver /tmp/etterminal
  else
    echo "WARNING: could not fetch Eternal Terminal binary"
  fi
fi

if [ -x /usr/bin/etserver ]; then
cat > /etc/systemd/system/etserver.service <<'UNIT'
[Unit]
Description=Eternal Terminal Server
After=network.target

[Service]
Type=simple
ExecStart=/usr/bin/etserver --port 2022
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
UNIT
  systemctl daemon-reload
  systemctl enable --now etserver.service 2>/dev/null || true
fi
curl -fsSL --retry 3 https://raw.githubusercontent.com/ejc3/t-claude/main/nosync-wrap -o /tmp/nw \
  && [ -s /tmp/nw ] && install -m 755 /tmp/nw /usr/local/bin/nosync-wrap && rm -f /tmp/nw

for u in ${join(" ", local.nextjs_users)} ubuntu; do
  id -u "$u" >/dev/null 2>&1 || continue
  echo "--- shell env for $u ---"
  sudo -u "$u" bash << 'USERSHELL' || echo "WARNING: shell env for $u had errors"
${local.user_shell_env}
USERSHELL
  chsh -s /usr/bin/zsh "$u" 2>/dev/null || true
done

# Atuin agent hooks (one absolute-path hook per event for Claude Code and Codex) are
# normalized inside local.user_shell_env above, for every account on every box.

# ---------------------------------------------------------------- user-level agent instructions
# A starter ~/.codex/AGENTS.md with ~/.claude/CLAUDE.md linked to it, for each account that has
# NEITHER (user-agents.tf). An account with either file is left exactly as it is, so a re-run
# changes nothing and an edit someone made is kept. Each account is seeded as itself.
${local.user_agents_seed_install}
/usr/local/bin/user-agents-seed ${join(" ", local.nextjs_users)} ubuntu || echo "WARNING: user-agents-seed failed for an account"

# ---------------------------------------------------------------- git identity
# Derived from `gh api user`, never hardcoded, so it cannot drift from the account that is
# actually logged in.
#
# WHY THIS MATTERS: without user.name/user.email git refuses to commit at all --
# "Author identity unknown / Please tell me who you are". An agent that hits this reports
# it as "you are not logged in to GitHub", which sends you looking at `gh auth` (which is
# fine) instead of at git config. Both kids had working gh auth AND a working credential
# helper and still could not commit.
#
# Uses GitHub's noreply address (<id>+<login>@users.noreply.github.com) so commits still
# attribute to their accounts without publishing a child's real email address in public
# commit history. Any per-repo override is cleared for the same reason -- a local
# user.email silently wins over this and re-exposes the real address.
for u in ${join(" ", local.nextjs_users)}; do
  id -u "$u" >/dev/null 2>&1 || continue
  GH_ID=$(sudo -u "$u" -H env HOME="/home/$u" gh api user --jq '.id' 2>/dev/null)
  GH_LOGIN=$(sudo -u "$u" -H env HOME="/home/$u" gh api user --jq '.login' 2>/dev/null)
  GH_NAME=$(sudo -u "$u" -H env HOME="/home/$u" gh api user --jq '.name // .login' 2>/dev/null)
  if [ -n "$GH_ID" ] && [ -n "$GH_LOGIN" ]; then
    sudo -u "$u" -H env HOME="/home/$u" git config --global user.name "$GH_NAME"
    sudo -u "$u" -H env HOME="/home/$u" git config --global user.email "$GH_ID+$GH_LOGIN@users.noreply.github.com"
    # git needs a credential helper of its own; gh being authenticated is not enough.
    sudo -u "$u" -H env HOME="/home/$u" gh auth setup-git >/dev/null 2>&1 || true

    # Lay down this user's starter repositories. Deliberately inside the "gh is
    # authenticated" branch: these are private, so cloning them as anyone else would
    # either fail outright or leave another account's token in the checkout. Skipped
    # when the directory already exists, so it never clobbers local work.
    # The template emits only one case arm per user; the cloning is a plain bash loop. A nested template loop here
    # welded each repository's `fi` onto the next one's `if` (the ~ markers eat the newline), a syntax error that
    # setup-sync's bash -n guard refuses, which would stop the box converging at all.
    starter_repos=""
    case "$u" in
%{~for ru, rl in local.nextjs_user_repos~}
      ${ru}) starter_repos="${join(" ", rl)}" ;;
%{~endfor~}
    esac
    for repo in $starter_repos; do
      if [ ! -d "/home/$u/$${repo##*/}" ]; then
        echo "cloning $repo for $u"
        sudo -u "$u" -H env HOME="/home/$u" \
          gh repo clone "$repo" "/home/$u/$${repo##*/}" >/dev/null 2>&1 \
          || echo "WARNING: could not clone $repo for $u (no access?)"
      fi
    done
    for r in /home/$u/*/; do
      [ -d "$r/.git" ] || continue
      sudo -u "$u" -H env HOME="/home/$u" git -C "$r" config --unset user.email 2>/dev/null || true
      sudo -u "$u" -H env HOME="/home/$u" git -C "$r" config --unset user.name 2>/dev/null || true
    done
    echo "git identity[$u]: $GH_NAME <$GH_ID+$GH_LOGIN@users.noreply.github.com>"
  else
    echo "git identity[$u]: not logged in to gh yet -- run 'gh auth login'"
  fi
done

# GitHub CLI, so each user can `gh auth login` under their own account
if ! command -v gh >/dev/null 2>&1; then
  curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
    | dd of=/usr/share/keyrings/githubcli-archive-keyring.gpg
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
    > /etc/apt/sources.list.d/github-cli.list
  apt-get update || true
  apt-get install -y gh || echo "WARNING: gh install failed"
fi

echo "nextjs-dev ready: users=${join(",", local.nextjs_users)}, tunnel=${local.nextjs_tunnel_id}"
SCRIPT
}

resource "aws_s3_object" "nextjs_user_data" {
  count        = var.enable_nextjs_dev ? 1 : 0
  bucket       = aws_s3_bucket.dev_scripts.id
  key          = "user-data/nextjs.sh"
  content      = local.nextjs_user_data
  content_type = "text/x-shellscript"
  tags         = { Name = "nextjs-dev-user-data" }
}
