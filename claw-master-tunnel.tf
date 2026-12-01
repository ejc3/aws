# claw-master-tunnel.tf
#
# A long-lived Cloudflare tunnel from the shared claw-master server (claw-master-server.tf) to
# machines OUTSIDE the VPC that have no AWS access and are awkward to enrol with a certificate: the
# kids' Macs. The inference host stays closed -- no inbound port -- and cloudflared on it dials OUT.
#
#   Mac:    claude  ->  claw-master connect --open 127.0.0.1:8444 --ca ca.pem
#                       cloudflared access tcp  (127.0.0.1:8444, presents an Access service token)
#           Cloudflare edge: Access enforces the service token for inference.cc-games.dev
#   Server: cloudflared (outbound tunnel)  ->  tcp://127.0.0.1:8444  ->  claw-master's OPEN listener
#
# THE OPEN LISTENER asks for no client certificate and is bound to LOOPBACK ONLY
# (`claw-master serve --open-loopback 127.0.0.1:8444`); the trust is the tunnel in front of it, and
# the only thing that can reach that address is cloudflared on this box (and administrators logged in
# to it). The certificate listener on the private address is unchanged and still demands a
# certificate, so the dev boxes keep their per-box identities. Nothing here weakens that.
#
# ACCESS. An exact hostname beats the *.cc-games.dev wildcard application, so this is its own
# application with ONE policy: a Cloudflare Access service token (non_identity). No person can log
# in to it and no allowlist applies. The token is long-lived (a year) so a Mac is set up once;
# revoking every Mac is deleting the token, and rotating it is a new token handed out again.
#
# SECRETS. The connector token (what cloudflared on the server runs with) is readable by the server's
# role alone. The service token (what a Mac presents) is readable by administrators alone; the owner
# hands it to a Mac with scripts/claw-master-mac-bundle.sh.
#
# APPS. The same tunnel also carries the Messages API for apps (`claw-master serve --api-loopback`,
# ejc3/CLIProxyAPI#53), on its own hostname over HTTPS: an app calls https://inference-api.cc-games.dev/v1/messages
# with its own Access service token in two headers. Only the credit API keys, Bedrock and the paid key serve it, never
# a subscription, and Claude Code never reaches the credits or Bedrock any other way. One token per app
# (local.claw_master_api_apps), each in its own secret, so one app is revoked without touching another.
locals {
  claw_master_tunnel_hostname = "inference.cc-games.dev"
  claw_master_open_port       = 8444 # loopback on the server; never opened in any security group
  claw_master_api_hostname    = "inference-api.cc-games.dev"
  claw_master_api_port        = 8445 # loopback on the server (Envoy); never opened in any security group

  # The apps that may call the API endpoint, each with its own service token and secret
  # (claude-master/api-access/<name>). `agent_checks` also lets fcvm-arm read it, for checking the endpoint from there.
  claw_master_api_apps = {
    "dolphin-labs" = { description = "dolphin-labs apps (the news pass)", agent_checks = false }
    "agent-checks" = { description = "checks of the endpoint from fcvm-arm", agent_checks = true }
  }

  cloudflared_version          = "2026.9.3"
  cloudflared_sha256_linux_arm = "aaeb2d7d0da3614634c7e03ab13487a1522c2e79165ed2929cfe23d5e95b326d"
}

resource "random_bytes" "claw_master_tunnel_secret" {
  length = 32
  # Bump only for an intentional, coordinated connector-token rotation.
  keepers = { rotation = "2026-10-01" }
}

resource "cloudflare_zero_trust_tunnel_cloudflared" "claw_master" {
  count      = var.enable_claw_master_server ? 1 : 0
  account_id = var.cloudflare_account_id
  name       = "claude-master"
  config_src = "cloudflare"

  tunnel_secret = random_bytes.claw_master_tunnel_secret.base64

  lifecycle { prevent_destroy = true }
}

resource "cloudflare_zero_trust_tunnel_cloudflared_config" "claw_master" {
  count      = var.enable_claw_master_server ? 1 : 0
  account_id = var.cloudflare_account_id
  tunnel_id  = cloudflare_zero_trust_tunnel_cloudflared.claw_master[0].id
  config = {
    ingress = [
      {
        hostname = local.claw_master_tunnel_hostname
        service  = "tcp://127.0.0.1:${local.claw_master_open_port}"
      },
      {
        hostname = local.claw_master_api_hostname
        service  = "http://127.0.0.1:${local.claw_master_api_port}"
      },
      { service = "http_status:404" },
    ]
  }

  # Routing is not installed until Access protects the hostname.
  depends_on = [cloudflare_zero_trust_access_application.claw_master, cloudflare_zero_trust_access_application.claw_master_api]
}

resource "cloudflare_dns_record" "claw_master" {
  count   = var.enable_claw_master_server ? 1 : 0
  zone_id = var.cc_games_zone_id
  name    = local.claw_master_tunnel_hostname
  type    = "CNAME"
  content = "${cloudflare_zero_trust_tunnel_cloudflared.claw_master[0].id}.cfargotunnel.com"
  proxied = true
  ttl     = 1
  comment = "claude-master inference tunnel (service-token Access only)"

  depends_on = [
    cloudflare_zero_trust_access_application.claw_master,
    cloudflare_zero_trust_tunnel_cloudflared_config.claw_master,
  ]
}

resource "cloudflare_dns_record" "claw_master_api" {
  count   = var.enable_claw_master_server ? 1 : 0
  zone_id = var.cc_games_zone_id
  name    = local.claw_master_api_hostname
  type    = "CNAME"
  content = "${cloudflare_zero_trust_tunnel_cloudflared.claw_master[0].id}.cfargotunnel.com"
  proxied = true
  ttl     = 1
  comment = "claude-master Messages API for apps (service-token Access only)"

  depends_on = [
    cloudflare_zero_trust_access_application.claw_master_api,
    cloudflare_zero_trust_tunnel_cloudflared_config.claw_master,
  ]
}

# The credential a Mac presents. Reaches only this application and can be revoked without touching
# any other service. Do not reuse the cc-games automation token.
resource "cloudflare_zero_trust_access_service_token" "claw_master_macs" {
  account_id = var.cloudflare_account_id
  name       = "claude-master-macs"
  duration   = "8760h" # 1 year

  lifecycle {
    create_before_destroy = true
  }
}

# The Windows PC's own credential (scripts/claw-master-windows-setup.sh), so it can be revoked without
# touching the Macs'.
resource "cloudflare_zero_trust_access_service_token" "claw_master_windows_pc" {
  account_id = var.cloudflare_account_id
  name       = "claude-master-windows-pc"
  duration   = "8760h" # 1 year

  lifecycle {
    create_before_destroy = true
  }
}

resource "cloudflare_zero_trust_access_policy" "claw_master_macs" {
  account_id       = var.cloudflare_account_id
  name             = "claude-master: Macs and the Windows PC with their service tokens"
  decision         = "non_identity"
  session_duration = "24h"

  # Either token: Access ORs the include rules.
  include = [
    { service_token = { token_id = cloudflare_zero_trust_access_service_token.claw_master_macs.id } },
    { service_token = { token_id = cloudflare_zero_trust_access_service_token.claw_master_windows_pc.id } },
  ]
}

resource "cloudflare_zero_trust_access_application" "claw_master" {
  account_id       = var.cloudflare_account_id
  name             = "claude-master inference (Macs)"
  domain           = local.claw_master_tunnel_hostname
  type             = "self_hosted"
  session_duration = "24h"
  policies = [{
    id         = cloudflare_zero_trust_access_policy.claw_master_macs.id
    precedence = 1
  }]
}

# Each app's credential for the API endpoint: reaches only that application, revoked on its own.
resource "cloudflare_zero_trust_access_service_token" "claw_master_api" {
  for_each   = local.claw_master_api_apps
  account_id = var.cloudflare_account_id
  name       = "claude-master-api-${each.key}"
  duration   = "8760h" # 1 year

  lifecycle {
    create_before_destroy = true
  }
}

resource "cloudflare_zero_trust_access_policy" "claw_master_api" {
  account_id       = var.cloudflare_account_id
  name             = "claude-master API: apps with their service tokens"
  decision         = "non_identity"
  session_duration = "24h"

  # Any app's token: Access ORs the include rules.
  include = [for name in sort(keys(local.claw_master_api_apps)) :
    { service_token = { token_id = cloudflare_zero_trust_access_service_token.claw_master_api[name].id } }
  ]
}

resource "cloudflare_zero_trust_access_application" "claw_master_api" {
  account_id       = var.cloudflare_account_id
  name             = "claude-master Messages API (apps)"
  domain           = local.claw_master_api_hostname
  type             = "self_hosted"
  session_duration = "24h"
  policies = [{
    id         = cloudflare_zero_trust_access_policy.claw_master_api.id
    precedence = 1
  }]
}

# What an app needs, in one secret per app: the endpoint and its two Access headers. Administrators read every one;
# fcvm-arm reads only those marked agent_checks. The app gets its value in its own environment (for a site, the
# vercel-env.tf way), never in a repository.
resource "aws_secretsmanager_secret" "claw_master_api_access" {
  for_each                = local.claw_master_api_apps
  name                    = "claude-master/api-access/${each.key}"
  description             = "Access service token for the claude-master Messages API: ${each.value.description}. See AGENTS.md, \"Apps calling Claude through the pool\"."
  recovery_window_in_days = 30
  tags                    = { Name = "claude-master/api-access/${each.key}", Managed = "terraform" }
}

resource "aws_secretsmanager_secret_version" "claw_master_api_access" {
  for_each  = local.claw_master_api_apps
  secret_id = aws_secretsmanager_secret.claw_master_api_access[each.key].id
  secret_string = jsonencode({
    base_url      = "https://${local.claw_master_api_hostname}"
    client_id     = cloudflare_zero_trust_access_service_token.claw_master_api[each.key].client_id
    client_secret = cloudflare_zero_trust_access_service_token.claw_master_api[each.key].client_secret
  })
}

resource "aws_secretsmanager_secret_policy" "claw_master_api_access" {
  for_each   = local.claw_master_api_apps
  secret_arn = aws_secretsmanager_secret.claw_master_api_access[each.key].arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "OnlyAdministrationOrItsCheckerCanRead"
      Effect    = "Deny"
      Principal = "*"
      Action    = "secretsmanager:GetSecretValue"
      Resource  = aws_secretsmanager_secret.claw_master_api_access[each.key].arn
      Condition = { ArnNotLike = { "aws:PrincipalArn" = concat(local.games_mp_admin_principals, each.value.agent_checks ? [aws_iam_role.dev_server.arn] : []) } }
    }]
  })
}

# fcvm-arm checks the endpoint on the apps' own path (Access, the tunnel, the server) after a deploy, with the
# agent-checks token only, and only from its own instance.
resource "aws_iam_role_policy" "dev_server_claw_master_api_checks" {
  count = var.enable_firecracker_instance ? 1 : 0
  name  = "read-claw-master-api-checks"
  role  = aws_iam_role.dev_server.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "secretsmanager:GetSecretValue"
      Resource  = [for name, app in local.claw_master_api_apps : aws_secretsmanager_secret.claw_master_api_access[name].arn if app.agent_checks]
      Condition = { StringEquals = { "ec2:SourceInstanceARN" = aws_instance.firecracker_dev[0].arn } }
    }]
  })
}

data "cloudflare_zero_trust_tunnel_cloudflared_token" "claw_master" {
  count      = var.enable_claw_master_server ? 1 : 0
  account_id = var.cloudflare_account_id
  tunnel_id  = cloudflare_zero_trust_tunnel_cloudflared.claw_master[0].id
  depends_on = [cloudflare_zero_trust_tunnel_cloudflared.claw_master]
}

resource "aws_secretsmanager_secret" "claw_master_tunnel_token" {
  count                   = var.enable_claw_master_server ? 1 : 0
  name                    = "claude-master/tunnel-token"
  description             = "Cloudflare connector token for the claude-master tunnel; read by the server's role only"
  recovery_window_in_days = 7
  tags                    = { Name = "claude-master/tunnel-token", Managed = "terraform" }
}

resource "aws_secretsmanager_secret_version" "claw_master_tunnel_token" {
  count         = var.enable_claw_master_server ? 1 : 0
  secret_id     = aws_secretsmanager_secret.claw_master_tunnel_token[0].id
  secret_string = data.cloudflare_zero_trust_tunnel_cloudflared_token.claw_master[0].token
}

resource "aws_secretsmanager_secret" "claw_master_mac_access" {
  name                    = "claude-master/mac-access"
  description             = "Cloudflare Access service token a Mac presents to reach the claude-master tunnel (administrators only; hand out with scripts/claw-master-mac-bundle.sh)"
  recovery_window_in_days = 30
  tags                    = { Name = "claude-master/mac-access", Managed = "terraform" }
}

resource "aws_secretsmanager_secret_version" "claw_master_mac_access" {
  secret_id = aws_secretsmanager_secret.claw_master_mac_access.id
  secret_string = jsonencode({
    client_id     = cloudflare_zero_trust_access_service_token.claw_master_macs.client_id
    client_secret = cloudflare_zero_trust_access_service_token.claw_master_macs.client_secret
    hostname      = local.claw_master_tunnel_hostname
    local_port    = local.claw_master_open_port
  })
}

resource "aws_secretsmanager_secret" "claw_master_windows_pc_access" {
  name                    = "claude-master/windows-pc-access"
  description             = "Cloudflare Access service token the Windows PC presents to reach the claude-master tunnel (administrators and fcvm-arm; delivered by scripts/claw-master-windows-setup.sh)"
  recovery_window_in_days = 30
  tags                    = { Name = "claude-master/windows-pc-access", Managed = "terraform" }
}

resource "aws_secretsmanager_secret_version" "claw_master_windows_pc_access" {
  secret_id = aws_secretsmanager_secret.claw_master_windows_pc_access.id
  secret_string = jsonencode({
    client_id     = cloudflare_zero_trust_access_service_token.claw_master_windows_pc.client_id
    client_secret = cloudflare_zero_trust_access_service_token.claw_master_windows_pc.client_secret
    hostname      = local.claw_master_tunnel_hostname
    local_port    = local.claw_master_open_port
  })
}

resource "aws_secretsmanager_secret_policy" "claw_master_tunnel_token" {
  count      = var.enable_claw_master_server ? 1 : 0
  secret_arn = aws_secretsmanager_secret.claw_master_tunnel_token[0].arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "OnlyAdministrationAndTheServerCanRead"
      Effect    = "Deny"
      Principal = "*"
      Action    = "secretsmanager:GetSecretValue"
      Resource  = aws_secretsmanager_secret.claw_master_tunnel_token[0].arn
      Condition = { ArnNotLike = { "aws:PrincipalArn" = concat(local.games_mp_admin_principals, [aws_iam_role.claw_master_server[0].arn]) } }
    }]
  })
}

resource "aws_secretsmanager_secret_policy" "claw_master_mac_access" {
  secret_arn = aws_secretsmanager_secret.claw_master_mac_access.arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "OnlyAdministrationCanRead"
      Effect    = "Deny"
      Principal = "*"
      Action    = "secretsmanager:GetSecretValue"
      Resource  = aws_secretsmanager_secret.claw_master_mac_access.arn
      Condition = { ArnNotLike = { "aws:PrincipalArn" = local.games_mp_admin_principals } }
    }]
  })
}

resource "aws_secretsmanager_secret_policy" "claw_master_windows_pc_access" {
  secret_arn = aws_secretsmanager_secret.claw_master_windows_pc_access.arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "OnlyAdministrationAndFcvmArmCanRead"
      Effect    = "Deny"
      Principal = "*"
      Action    = "secretsmanager:GetSecretValue"
      Resource  = aws_secretsmanager_secret.claw_master_windows_pc_access.arn
      Condition = { ArnNotLike = { "aws:PrincipalArn" = concat(local.games_mp_admin_principals, [aws_iam_role.dev_server.arn]) } }
    }]
  })
}

# fcvm-arm sets the PC up over its reverse SSH tunnel (scripts/claw-master-windows-setup.sh), so it reads
# the PC's token; as for the MacBook's SSH token (macbook-ssh.tf), only credentials of its own instance.
# The token opens only the pool's tunnel, which fcvm-arm already uses with its own certificate.
resource "aws_iam_role_policy" "dev_server_claw_master_windows_pc" {
  count = var.enable_firecracker_instance ? 1 : 0
  name  = "read-claw-master-windows-pc-access"
  role  = aws_iam_role.dev_server.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "secretsmanager:GetSecretValue"
      Resource  = aws_secretsmanager_secret.claw_master_windows_pc_access.arn
      Condition = { StringEquals = { "ec2:SourceInstanceARN" = aws_instance.firecracker_dev[0].arn } }
    }]
  })
}

resource "aws_iam_role_policy" "claw_master_server_tunnel_token" {
  count = var.enable_claw_master_server ? 1 : 0
  name  = "tunnel-token"
  role  = aws_iam_role.claw_master_server[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "ReadItsOwnConnectorToken"
      Effect   = "Allow"
      Action   = "secretsmanager:GetSecretValue"
      Resource = aws_secretsmanager_secret.claw_master_tunnel_token[0].arn
    }]
  })
}

output "claw_master_api_hostname" {
  description = "The hostname apps call the Messages API on (with their Access service token)"
  value       = local.claw_master_api_hostname
}

output "claw_master_tunnel_hostname" {
  description = "The hostname a Mac's `cloudflared access tcp` connects to"
  value       = local.claw_master_tunnel_hostname
}
