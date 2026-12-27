# SSH to the two leased MacRun Macs (macrun-unit-06 and macrun-unit-17: CI runners, the machines themselves, no VM), built
# like the MacBook Air's (air-ssh.tf): a tunnel and Access in front of each Mac's Remote Login, so a connection needs both
# Cloudflare Access and an SSH key the Mac authorizes. No inbound port, and no tailnet on the client's side.
#
#   macrun-06-ssh.cc-games.dev, macrun-17-ssh.cc-games.dev  -> macOS Remote Login (ssh://127.0.0.1:22) on that Mac
#
# Who gets in (owner, 2026-12-26: "Get access to the rented Mac"): service tokens only, one per Mac and client account,
# each in its own secret, plus EJ in a browser through the browser-manager owner policy. Until then they were reachable
# only over the owner's Tailscale share (via EJ's MacBook), so nobody who saw a slow job on a dev box could look at the
# machine directly (#1725: one simulator where its twin runs two, for want of memory).
#
#   fcvm-arm, ubuntu       macrun-NN-ssh-access-fcvm            (fcvm-arm's instance only; the connector's setup goes through it)
#   nextjs-ct, ejc3        macrun-NN-ssh-access-nextjs-ejc3     (nextjs-dev-role; denied to every member's container by the
#                                                                owner's one pattern, *-ssh-access-nextjs-ejc3-*)
#
# Each token opens only the Access gate; the Mac still wants that account's own key (~/.ssh/to-macrun-NN, made on the box
# by mac-ssh-client.tf as that account; its private half never leaves the box). The connector token's SECRET is
# administration-only, and scripts/mac-ssh-connector-setup.sh installs it with --lan via a Tailscale-capable host or
# ProxyJump SSH alias. CI jobs of dolphin-labs-hq run as the account every client logs in as: what a job could take from the connector's
# file is a rogue connector for this one tunnel (Access still gates every request, and every client pins the host key).
# Nothing signs there (macrun-setup.sh refuses a Mac with a signing identity), and nothing of a client is on the Mac.

locals {
  macrun_ssh_units = {
    "06" = "macrun-unit-06"
    "17" = "macrun-unit-17"
  }
  macrun_ssh_hostnames = { for n, unit in local.macrun_ssh_units : n => "macrun-${n}-ssh.cc-games.dev" }
  macrun_ssh_admins = [
    "arn:aws:iam::${data.aws_caller_identity.current.account_id}:root",
    aws_iam_role.jumpbox_admin[0].arn,
  ]
  # One service token and one secret per Mac and client account. `reader` is the one role besides administration that may
  # read it.
  macrun_ssh_readers = {
    fcvm        = { reader = aws_iam_role.dev_server.arn, who = "fcvm-arm ubuntu" }
    nextjs-ejc3 = { reader = aws_iam_role.nextjs_dev.arn, who = "nextjs ejc3" }
  }
  macrun_ssh_clients = merge([for n, unit in local.macrun_ssh_units : {
    for box, c in local.macrun_ssh_readers : "${n}-${box}" => {
      unit = n, box = box, secret = "macrun-${n}-ssh-access-${box}", reader = c.reader, who = c.who
    }
  }]...)
}

resource "cloudflare_zero_trust_access_service_token" "macrun_ssh" {
  for_each   = local.macrun_ssh_clients
  account_id = var.cloudflare_account_id
  name       = "macrun-${each.value.unit}-ssh-${each.value.box}"
  duration   = "8760h"
  lifecycle {
    create_before_destroy = true
  }
}

# The clients' way in, per Mac: that Mac's service tokens, and no person.
resource "cloudflare_zero_trust_access_policy" "macrun_ssh_clients" {
  for_each         = local.macrun_ssh_units
  account_id       = var.cloudflare_account_id
  name             = "${each.value} SSH: clients' service tokens"
  decision         = "non_identity"
  session_duration = "12h"
  include = [for k in sort(keys(local.macrun_ssh_clients)) : { service_token = { token_id = cloudflare_zero_trust_access_service_token.macrun_ssh[k].id } }
  if local.macrun_ssh_clients[k].unit == each.key]
}

resource "cloudflare_zero_trust_access_application" "macrun_ssh" {
  for_each         = local.macrun_ssh_units
  account_id       = var.cloudflare_account_id
  name             = "${each.value} SSH"
  domain           = local.macrun_ssh_hostnames[each.key]
  type             = "self_hosted"
  session_duration = "12h"
  allowed_idps = concat(
    cloudflare_zero_trust_access_identity_provider.google[*].id,
    [cloudflare_zero_trust_access_identity_provider.onetimepin.id],
  )

  # The policy attachment MUST be declared here; see cc_games_dev in cloudflare.tf.
  policies = [
    {
      id         = cloudflare_zero_trust_access_policy.browser_manager_owner.id
      precedence = 1
    },
    {
      id         = cloudflare_zero_trust_access_policy.macrun_ssh_clients[each.key].id
      precedence = 2
    },
  ]
}

resource "cloudflare_zero_trust_tunnel_cloudflared" "macrun_ssh" {
  for_each   = local.macrun_ssh_units
  account_id = var.cloudflare_account_id
  name       = "macrun-${each.key}-ssh"
  config_src = "cloudflare"
}

resource "cloudflare_zero_trust_tunnel_cloudflared_config" "macrun_ssh" {
  for_each   = local.macrun_ssh_units
  account_id = var.cloudflare_account_id
  tunnel_id  = cloudflare_zero_trust_tunnel_cloudflared.macrun_ssh[each.key].id
  config = {
    ingress = [
      {
        hostname = local.macrun_ssh_hostnames[each.key]
        service  = "ssh://127.0.0.1:22"
        # The connector itself refuses a request without a valid Access token for this application.
        origin_request = {
          access = {
            required  = true
            team_name = "ejc3"
            aud_tag   = [cloudflare_zero_trust_access_application.macrun_ssh[each.key].aud]
          }
        }
      },
      { service = "http_status:404" },
    ]
  }
}

# Overrides the *.cc-games.dev wildcard (which points at the nextjs-dev tunnel).
resource "cloudflare_dns_record" "macrun_ssh" {
  for_each = local.macrun_ssh_units
  zone_id  = var.cc_games_zone_id
  name     = local.macrun_ssh_hostnames[each.key]
  type     = "CNAME"
  content  = "${cloudflare_zero_trust_tunnel_cloudflared.macrun_ssh[each.key].id}.cfargotunnel.com"
  proxied  = true
  ttl      = 1
  comment  = "${each.value} SSH; Access-gated"
  depends_on = [
    cloudflare_zero_trust_access_application.macrun_ssh,
    cloudflare_zero_trust_tunnel_cloudflared_config.macrun_ssh,
  ]
}

data "cloudflare_zero_trust_tunnel_cloudflared_token" "macrun_ssh" {
  for_each   = local.macrun_ssh_units
  account_id = var.cloudflare_account_id
  tunnel_id  = cloudflare_zero_trust_tunnel_cloudflared.macrun_ssh[each.key].id
}

resource "aws_secretsmanager_secret" "macrun_ssh_tunnel" {
  for_each                = local.macrun_ssh_units
  name                    = "macrun-${each.key}-ssh-tunnel-token"
  description             = "Connector token for ${each.value}'s SSH tunnel only (installed on that Mac by scripts/mac-ssh-connector-setup.sh); readable here by administration only"
  recovery_window_in_days = 30
  tags                    = { Managed = "terraform", Name = "macrun-${each.key}-ssh-tunnel-token" }
}

resource "aws_secretsmanager_secret_version" "macrun_ssh_tunnel" {
  for_each      = local.macrun_ssh_units
  secret_id     = aws_secretsmanager_secret.macrun_ssh_tunnel[each.key].id
  secret_string = data.cloudflare_zero_trust_tunnel_cloudflared_token.macrun_ssh[each.key].token
}

resource "aws_secretsmanager_secret_policy" "macrun_ssh_tunnel" {
  for_each   = local.macrun_ssh_units
  secret_arn = aws_secretsmanager_secret.macrun_ssh_tunnel[each.key].arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "OnlyAdministrationCanRead"
      Effect    = "Deny"
      Principal = "*"
      Action    = "secretsmanager:GetSecretValue"
      Resource  = aws_secretsmanager_secret.macrun_ssh_tunnel[each.key].arn
      Condition = {
        ArnNotEquals = { "aws:PrincipalArn" = local.macrun_ssh_admins }
      }
    }]
  })
}

resource "aws_secretsmanager_secret" "macrun_ssh_access" {
  for_each                = local.macrun_ssh_clients
  name                    = each.value.secret
  description             = "Cloudflare Access service token for ${each.value.who}'s SSH to ${local.macrun_ssh_units[each.value.unit]} (JSON: client_id, client_secret, hostname)"
  recovery_window_in_days = 30
  tags                    = { Managed = "terraform", Name = each.value.secret }
}

resource "aws_secretsmanager_secret_version" "macrun_ssh_access" {
  for_each  = local.macrun_ssh_clients
  secret_id = aws_secretsmanager_secret.macrun_ssh_access[each.key].id
  secret_string = jsonencode({
    client_id     = cloudflare_zero_trust_access_service_token.macrun_ssh[each.key].client_id
    client_secret = cloudflare_zero_trust_access_service_token.macrun_ssh[each.key].client_secret
    hostname      = local.macrun_ssh_hostnames[each.value.unit]
  })
}

resource "aws_secretsmanager_secret_policy" "macrun_ssh_access" {
  for_each   = local.macrun_ssh_clients
  secret_arn = aws_secretsmanager_secret.macrun_ssh_access[each.key].arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "OnlyAdministrationAndItsClientCanRead"
      Effect    = "Deny"
      Principal = "*"
      Action    = "secretsmanager:GetSecretValue"
      Resource  = aws_secretsmanager_secret.macrun_ssh_access[each.key].arn
      Condition = {
        ArnNotEquals = { "aws:PrincipalArn" = concat(local.macrun_ssh_admins, [each.value.reader]) }
      }
    }]
  })
}

# fcvm-arm's read of its tokens is a statement of assume-constellation-terraform (ReadTheMiniSshTokens in
# constellation-account.tf, pinned to fcvm-arm's instance), as the Air's is.

resource "aws_iam_role_policy" "nextjs_dev_macrun_ssh" {
  name = "read-macrun-ssh"
  role = aws_iam_role.nextjs_dev.id
  # Only once every member's session policy denies the owner's tokens (OwnerOnlySecrets, by name pattern): without this the
  # grant could land in the same apply before a member's policy update.
  depends_on = [aws_iam_policy.nextjs_ct_member]
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "secretsmanager:GetSecretValue"
      Resource = [for k, c in local.macrun_ssh_clients : aws_secretsmanager_secret.macrun_ssh_access[k].arn if c.box == "nextjs-ejc3"]
    }]
  })
}

output "macrun_ssh" {
  description = "SSH to the leased MacRun Macs through Cloudflare (no credentials)"
  value = { for n, unit in local.macrun_ssh_units : unit => {
    hostname           = local.macrun_ssh_hostnames[n]
    tunnel_secret_name = aws_secretsmanager_secret.macrun_ssh_tunnel[n].name
    access_secrets     = { for k, c in local.macrun_ssh_clients : c.box => aws_secretsmanager_secret.macrun_ssh_access[k].name if c.unit == n }
  } }
}
