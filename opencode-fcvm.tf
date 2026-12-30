# opencode-fcvm.tf
#
# Owner-only OpenCode 2 shared web service on fcvm-metal-arm (opencode-fcvm.cc-games.dev), behind its own
# exact-host Cloudflare Access application and dedicated remotely managed Cloudflare Tunnel. Mirrors the
# nextjs-ct OpenCode architecture (opencode-web.tf) and the fcvm-codex-seed pattern (claude-remote-control.tf):
#   - opencode-web@ubuntu.service: loopback OpenCode server (127.0.0.1:49374), ABLIT_KEY in env only
#   - opencode-web-proxy@ubuntu.service: private unprivileged nginx on 127.0.0.1:49375 injecting Basic Auth
#     and serving the Access session-recovery service worker
#   - opencode-fcvm-tunnel.service: cloudflared reading opencode-fcvm-tunnel-token via --token-file (0600)
#   - fcvm-opencode-seed.{service,timer}: idempotent loopback session seeder mirroring fcvm-claude-rc repos
#     and live main tmux windows every 5 minutes
#
# Note on IAM budget: dev-server-role is near its inline and managed policy limits, so access to
# opencode-fcvm-tunnel-token is granted directly by the secret's own resource policy, pinned to
# fcvm-metal-arm's exact EC2 instance credentials via aws:userid (Secrets Manager's validator
# rejects ec2:SourceInstanceARN; see browser-run.tf).
locals {
  opencode_fcvm = {
    hostname      = "opencode-fcvm.${local.nextjs_domain}"
    user          = "ubuntu"
    port          = 49374
    proxy_port    = 49375
    loopback_only = true
  }

  opencode_fcvm_arm_userids = [
    for id in(var.enable_firecracker_ohio_instance ? aws_instance.firecracker_dev_ohio[*].id : aws_instance.firecracker_dev[*].id) :
    "${aws_iam_role.dev_server.unique_id}:${id}"
  ]
  opencode_fcvm_read_actions = [
    "secretsmanager:GetSecretValue",
    "secretsmanager:BatchGetSecretValue",
  ]

  opencode_fcvm_config_json = jsonencode({
    opencode_web_users = {
      (local.opencode_fcvm.user) = {
        hostname      = local.opencode_fcvm.hostname
        port          = local.opencode_fcvm.port
        proxy_port    = local.opencode_fcvm.proxy_port
        loopback_only = true
      }
    }
  })

  opencode_fcvm_setup_script = <<-SETUP
#!/bin/bash
# Converge OpenCode 2 web, loopback proxy, Cloudflare tunnel, and Claude-mirroring session seeding on
# fcvm-metal-arm. Never invokes apt, dpkg, or snap (nginx and cloudflared are preinstalled).
set -euo pipefail
U="ubuntu"
H="/home/$U"
BIN="$H/.opencode/bin/opencode"

[ -x /usr/sbin/nginx ] || { echo "opencode-fcvm: /usr/sbin/nginx missing" >&2; exit 1; }
[ -x "$H/.local/bin/cloudflared" ] || { echo "opencode-fcvm: $H/.local/bin/cloudflared missing" >&2; exit 1; }

install_b64() {
  local mode="$1" dest="$2" b64="$3"
  install -d "$(dirname "$dest")"
  printf '%s' "$b64" | base64 -d > "$dest.new"
  chmod "$mode" "$dest.new"
  mv -f "$dest.new" "$dest"
}

install_b64 755 /usr/local/bin/opencode-web '${base64encode(file("${path.module}/scripts/nextjs-ct/ct/opencode-web"))}'
install_b64 755 /usr/local/bin/opencode-web-proxy '${base64encode(file("${path.module}/scripts/nextjs-ct/ct/opencode-web-proxy"))}'
install_b64 644 /usr/local/bin/opencode-web-service-worker.js '${base64encode(file("${path.module}/scripts/nextjs-ct/ct/opencode-web-service-worker.js"))}'
install_b64 644 /usr/local/bin/opencode-web-access-refresh.html '${base64encode(file("${path.module}/scripts/nextjs-ct/ct/opencode-web-access-refresh.html"))}'
install_b64 755 /usr/local/bin/opencode-seed-session '${base64encode(file("${path.module}/scripts/nextjs-ct/ct/opencode-seed-session"))}'
install_b64 755 /usr/local/bin/opencode-fcvm-tunnel '${base64encode(file("${path.module}/scripts/opencode-fcvm-tunnel"))}'
install_b64 644 /etc/opencode-web/config.json '${base64encode(local.opencode_fcvm_config_json)}'
install_b64 644 /etc/systemd/system/opencode-web@.service '${base64encode(file("${path.module}/scripts/nextjs-ct/ct/units/opencode-web@.service"))}'

cat > /etc/systemd/system/opencode-web-proxy@.service.new <<'UNIT'
[Unit]
Description=Cloudflare-authenticated browser connection to OpenCode for %i
Requires=opencode-web@%i.service
After=opencode-web@%i.service
PartOf=opencode-web@%i.service
StartLimitIntervalSec=0

[Service]
User=%i
Environment=HOME=/home/%i
Environment=OPENCODE_WEB_CONFIG=/etc/opencode-web/config.json
WorkingDirectory=/home/%i
RuntimeDirectory=opencode-web-proxy-%i
RuntimeDirectoryMode=0700
UMask=0077
ExecStart=/usr/local/bin/opencode-web-proxy
ExecReload=/usr/local/bin/opencode-web-proxy --reload
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
UNIT
chmod 644 /etc/systemd/system/opencode-web-proxy@.service.new
mv -f /etc/systemd/system/opencode-web-proxy@.service.new /etc/systemd/system/opencode-web-proxy@.service

cat > /etc/systemd/system/opencode-fcvm-tunnel.service.new <<'UNIT'
[Unit]
Description=Cloudflare Tunnel for OpenCode web on fcvm-metal-arm
After=network-online.target opencode-web-proxy@ubuntu.service
Wants=network-online.target opencode-web-proxy@ubuntu.service
StartLimitIntervalSec=0

[Service]
User=ubuntu
Environment=HOME=/home/ubuntu
WorkingDirectory=/home/ubuntu
RuntimeDirectory=opencode-fcvm-tunnel
RuntimeDirectoryMode=0700
UMask=0077
ExecStart=/usr/local/bin/opencode-fcvm-tunnel
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
UNIT
chmod 644 /etc/systemd/system/opencode-fcvm-tunnel.service.new
mv -f /etc/systemd/system/opencode-fcvm-tunnel.service.new /etc/systemd/system/opencode-fcvm-tunnel.service

cat > /etc/systemd/system/fcvm-opencode-seed.service.new <<'UNIT'
[Unit]
Description=Seed OpenCode sessions mirroring fcvm-claude-rc repositories for ubuntu
After=opencode-web@ubuntu.service fcvm-claude-rc.service network-online.target
Wants=opencode-web@ubuntu.service

[Service]
Type=oneshot
User=ubuntu
Environment=HOME=/home/ubuntu
WorkingDirectory=/home/ubuntu
ExecCondition=/bin/sh -c 'test -s /home/ubuntu/.config/opencode/service.json'
ExecStart=/usr/local/bin/opencode-seed-session --from /home/ubuntu/.local/state/fcvm-claude/repos
TimeoutStartSec=120

[Install]
WantedBy=multi-user.target
UNIT
chmod 644 /etc/systemd/system/fcvm-opencode-seed.service.new
mv -f /etc/systemd/system/fcvm-opencode-seed.service.new /etc/systemd/system/fcvm-opencode-seed.service

cat > /etc/systemd/system/fcvm-opencode-seed.timer.new <<'TIMER'
[Unit]
Description=Keep OpenCode sessions synced with fcvm-claude-rc repositories

[Timer]
OnBootSec=2min
OnUnitInactiveSec=5min
Unit=fcvm-opencode-seed.service

[Install]
WantedBy=timers.target
TIMER
chmod 644 /etc/systemd/system/fcvm-opencode-seed.timer.new
mv -f /etc/systemd/system/fcvm-opencode-seed.timer.new /etc/systemd/system/fcvm-opencode-seed.timer

# Keep OpenCode installed at the pinned release and ablated default (never clobbers custom configs).
sudo -u "$U" -H bash <<'OPENCODESETUP'
${local.opencode_user_setup}
OPENCODESETUP

as_user() { sudo -u "$U" -H env HOME="$H" "$@"; }
if [ "$(as_user "$BIN" service get hostname 2>/dev/null || true)" != 127.0.0.1 ]; then
  as_user "$BIN" service set hostname 127.0.0.1
fi
if [ "$(as_user "$BIN" service get port 2>/dev/null || true)" != "${local.opencode_fcvm.port}" ]; then
  as_user "$BIN" service set port "${local.opencode_fcvm.port}"
fi

systemctl daemon-reload
WEB_RESTART=""
if systemctl is-active --quiet "opencode-web@$U.service"; then
  MAINPID=$(systemctl show -p MainPID --value "opencode-web@$U.service" 2>/dev/null || echo 0)
  if [ "$MAINPID" -gt 1 ] 2>/dev/null; then
    EXE=$(readlink "/proc/$MAINPID/exe" 2>/dev/null || true)
    BIN_REAL=$(readlink -f "$BIN" 2>/dev/null || echo "$BIN")
    case "$EXE" in
      *" (deleted)") WEB_RESTART=1 ;;
      *) [ -n "$EXE" ] && [ "$EXE" != "$BIN_REAL" ] && WEB_RESTART=1 ;;
    esac
  fi
  if [ -z "$WEB_RESTART" ] && [ -x "$BIN" ]; then
    NOW_EPOCH=$(date +%s)
    BIN_CTIME=$(stat -L -c %Z "$BIN" 2>/dev/null || echo 0)
    CFG_CTIME=$(stat -L -c %Z "$H/.config/opencode/opencode.jsonc" 2>/dev/null || echo 0)
    START_TS=$(systemctl show -p ActiveEnterTimestamp --value "opencode-web@$U.service" 2>/dev/null || true)
    START_EPOCH=""
    [ -n "$START_TS" ] && START_EPOCH=$(date -d "$START_TS" +%s 2>/dev/null || true)
    START_EPOCH="$${START_EPOCH:-$NOW_EPOCH}"
    if [ "$BIN_CTIME" -gt "$START_EPOCH" ] || [ "$CFG_CTIME" -gt "$START_EPOCH" ]; then
      WEB_RESTART=1
    fi
  fi
fi

PROXY_ACTIVE=""
systemctl is-active --quiet "opencode-web-proxy@$U.service" && PROXY_ACTIVE=1
systemctl enable --now "opencode-web@$U.service"
[ -z "$WEB_RESTART" ] || systemctl restart "opencode-web@$U.service"

SVC_JSON="$H/.config/opencode/service.json"
for _ in $(seq 1 20); do
  if [ -s "$SVC_JSON" ] && jq -e '(.password // "") != ""' "$SVC_JSON" >/dev/null 2>&1; then
    break
  fi
  sleep 1
done

systemctl enable --now "opencode-web-proxy@$U.service"
[ -z "$PROXY_ACTIVE" ] || [ -n "$WEB_RESTART" ] || systemctl reload "opencode-web-proxy@$U.service"
systemctl enable --now opencode-fcvm-tunnel.service
systemctl enable --now fcvm-opencode-seed.timer
systemctl enable fcvm-opencode-seed.service
systemctl start --no-block fcvm-opencode-seed.service
echo "opencode-fcvm: converged"
SETUP
}

resource "cloudflare_zero_trust_access_application" "opencode_web_fcvm" {
  account_id       = var.cloudflare_account_id
  name             = "OpenCode web (fcvm)"
  domain           = local.opencode_fcvm.hostname
  type             = "self_hosted"
  session_duration = "24h"
  allowed_idps = concat(
    cloudflare_zero_trust_access_identity_provider.github[*].id,
    cloudflare_zero_trust_access_identity_provider.google[*].id,
    [cloudflare_zero_trust_access_identity_provider.onetimepin.id],
  )
  policies = [{ id = cloudflare_zero_trust_access_policy.opencode_web_owner.id, precedence = 1 }]
}

resource "random_bytes" "opencode_web_fcvm_tunnel_secret" {
  length  = 32
  keepers = { rotation = "2026-12-30" }
}

resource "cloudflare_zero_trust_tunnel_cloudflared" "opencode_web_fcvm" {
  account_id    = var.cloudflare_account_id
  name          = "opencode-fcvm"
  config_src    = "cloudflare"
  tunnel_secret = random_bytes.opencode_web_fcvm_tunnel_secret.base64
}

resource "cloudflare_zero_trust_tunnel_cloudflared_config" "opencode_web_fcvm" {
  account_id = var.cloudflare_account_id
  tunnel_id  = cloudflare_zero_trust_tunnel_cloudflared.opencode_web_fcvm.id
  config = {
    ingress = [
      {
        hostname = local.opencode_fcvm.hostname
        service  = "http://127.0.0.1:${local.opencode_fcvm.proxy_port}"
        origin_request = {
          access = {
            required  = true
            team_name = "ejc3"
            aud_tag   = [cloudflare_zero_trust_access_application.opencode_web_fcvm.aud]
          }
        }
      },
      { service = "http_status:404" },
    ]
  }

  depends_on = [cloudflare_zero_trust_access_application.opencode_web_fcvm]
}

resource "cloudflare_dns_record" "opencode_web_fcvm" {
  zone_id = var.cc_games_zone_id
  name    = local.opencode_fcvm.hostname
  type    = "CNAME"
  content = "${cloudflare_zero_trust_tunnel_cloudflared.opencode_web_fcvm.id}.cfargotunnel.com"
  proxied = true
  ttl     = 1
  comment = "Owner-only OpenCode web tunnel for fcvm-metal-arm"

  depends_on = [
    cloudflare_zero_trust_access_application.opencode_web_fcvm,
    cloudflare_zero_trust_tunnel_cloudflared_config.opencode_web_fcvm,
    aws_secretsmanager_secret_version.opencode_web_fcvm_tunnel_token,
  ]
}

data "cloudflare_zero_trust_tunnel_cloudflared_token" "opencode_web_fcvm" {
  account_id = var.cloudflare_account_id
  tunnel_id  = cloudflare_zero_trust_tunnel_cloudflared.opencode_web_fcvm.id
  depends_on = [cloudflare_zero_trust_tunnel_cloudflared.opencode_web_fcvm]
}

resource "aws_secretsmanager_secret" "opencode_web_fcvm_tunnel_token" {
  name                    = "opencode-fcvm-tunnel-token"
  description             = "Cloudflare connector token for the owner-only opencode-fcvm tunnel (fcvm-metal-arm only)"
  recovery_window_in_days = 7
  tags                    = { Name = "opencode-fcvm-tunnel-token", Managed = "terraform" }
}

# Resource-based grant pinned to fcvm-metal-arm's exact EC2 instance credentials via aws:userid
# (browser-run.tf pattern; Secrets Manager's validator rejects ec2:SourceInstanceARN).
resource "aws_secretsmanager_secret_policy" "opencode_web_fcvm_tunnel_token" {
  secret_arn          = aws_secretsmanager_secret.opencode_web_fcvm_tunnel_token.arn
  block_public_policy = true
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(
      [{
        Sid       = "DenyOtherPrincipals"
        Effect    = "Deny"
        Principal = "*"
        Action    = local.opencode_fcvm_read_actions
        Resource  = aws_secretsmanager_secret.opencode_web_fcvm_tunnel_token.arn
        Condition = {
          ArnNotLike = {
            "aws:PrincipalArn" = concat(
              local.games_mp_admin_principals,
              length(local.opencode_fcvm_arm_userids) == 1 ? [aws_iam_role.dev_server.arn] : [],
            )
          }
        }
      }],
      [for user_id in local.opencode_fcvm_arm_userids : {
        Sid       = "ReadFromPrimaryArmCredentials"
        Effect    = "Allow"
        Principal = { AWS = aws_iam_role.dev_server.arn }
        Action    = "secretsmanager:GetSecretValue"
        Resource  = aws_secretsmanager_secret.opencode_web_fcvm_tunnel_token.arn
        Condition = { StringEquals = { "aws:userid" = user_id } }
      }],
      [for user_id in local.opencode_fcvm_arm_userids : {
        Sid       = "DenyDevRoleWithoutPrimaryArmCredentials"
        Effect    = "Deny"
        Principal = "*"
        Action    = local.opencode_fcvm_read_actions
        Resource  = aws_secretsmanager_secret.opencode_web_fcvm_tunnel_token.arn
        Condition = {
          ArnEquals               = { "aws:PrincipalArn" = aws_iam_role.dev_server.arn }
          StringNotEqualsIfExists = { "aws:userid" = user_id }
        }
      }],
    )
  })
}

resource "aws_secretsmanager_secret_version" "opencode_web_fcvm_tunnel_token" {
  secret_id     = aws_secretsmanager_secret.opencode_web_fcvm_tunnel_token.id
  secret_string = data.cloudflare_zero_trust_tunnel_cloudflared_token.opencode_web_fcvm.token
  depends_on    = [aws_secretsmanager_secret_policy.opencode_web_fcvm_tunnel_token]
}

resource "aws_s3_object" "opencode_fcvm_setup" {
  bucket       = aws_s3_bucket.dev_scripts.id
  key          = "user-data/opencode-fcvm-setup.sh"
  content      = local.opencode_fcvm_setup_script
  content_type = "text/x-shellscript"
  tags         = { Name = "opencode-fcvm-setup" }

  depends_on = [
    cloudflare_zero_trust_access_application.opencode_web_fcvm,
    cloudflare_zero_trust_tunnel_cloudflared_config.opencode_web_fcvm,
    cloudflare_dns_record.opencode_web_fcvm,
    aws_secretsmanager_secret_version.opencode_web_fcvm_tunnel_token,
  ]
}

resource "aws_ssm_association" "opencode_fcvm_ohio" {
  provider = aws.ohio
  count    = var.enable_firecracker_ohio_instance ? 1 : 0

  name                             = "AWS-RunShellScript"
  association_name                 = "opencode-fcvm-setup"
  schedule_expression              = "rate(1 day)"
  max_concurrency                  = "1"
  max_errors                       = "1"
  wait_for_success_timeout_seconds = 300

  targets {
    key    = "InstanceIds"
    values = [aws_instance.firecracker_dev_ohio[0].id]
  }

  parameters = {
    executionTimeout = "300"
    commands = join("\n", [
      "set -euo pipefail",
      "export PATH=\"$PATH:/usr/local/bin:/snap/bin\"",
      "tmp=$(mktemp)",
      "trap 'rm -f \"$tmp\"' EXIT",
      "aws s3 cp 's3://${aws_s3_bucket.dev_scripts.id}/${aws_s3_object.opencode_fcvm_setup.key}' \"$tmp\" --region ${var.aws_region} --only-show-errors",
      "echo '${sha256(local.opencode_fcvm_setup_script)}  '\"$tmp\" | sha256sum -c --quiet",
      "bash \"$tmp\"",
    ])
  }

  depends_on = [aws_s3_object.opencode_fcvm_setup]
}
