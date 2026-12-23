# zero-cache's own address in staging, for an app that runs it as a service of its own beside its API: a second tunnel,
# whose connector runs in zero-cache's task. Everything that reaches a tunnel goes to any of its connectors, so one tunnel
# cannot serve two different tasks. The first address (stage.tf) goes on carrying the sync connection for as long as
# zero-cache runs in the first tunnel's task too: every client has to use this one before the two are parted.
#
# It carries two paths and nothing else: the connection every Zero client opens, and "/", for the check from outside AWS.
# zero-cache answers that with 200 and one word once it serves, and not at all before, so the check needs a time limit.

locals {
  sync_on = local.stage_on && try(var.stage.sync_hostname, null) != null
}

# As stage.tf's `public`: no sign-in at the edge, since the app's own token goes with each connection.
resource "cloudflare_zero_trust_access_application" "sync" {
  count        = local.sync_on ? 1 : 0
  account_id   = var.stage.cloudflare_account_id
  name         = "${var.ou_name} staging sync (public; the API's own token)"
  type         = "self_hosted"
  domain       = var.stage.sync_hostname
  destinations = [{ type = "public", uri = var.stage.sync_hostname }]
  policies     = [{ id = cloudflare_zero_trust_access_policy.public[0].id, precedence = 1 }]
}

resource "cloudflare_zero_trust_tunnel_cloudflared" "sync" {
  count      = local.sync_on ? 1 : 0
  account_id = var.stage.cloudflare_account_id
  name       = "${var.app}-stage-sync"
  config_src = "cloudflare"
}

resource "cloudflare_zero_trust_tunnel_cloudflared_config" "sync" {
  count      = local.sync_on ? 1 : 0
  account_id = var.stage.cloudflare_account_id
  tunnel_id  = cloudflare_zero_trust_tunnel_cloudflared.sync[0].id
  config = {
    ingress = [
      {
        hostname = var.stage.sync_hostname
        path     = local.sync_path_regex
        service  = "http://localhost:${var.stage.zero_port}"
      },
      {
        hostname = var.stage.sync_hostname
        path     = "^/$"
        service  = "http://localhost:${var.stage.zero_port}"
      },
      { service = "http_status:404" },
    ]
  }
}

resource "cloudflare_dns_record" "sync" {
  count   = local.sync_on ? 1 : 0
  zone_id = var.stage.zone_id
  name    = var.stage.sync_hostname
  type    = "CNAME"
  content = "${cloudflare_zero_trust_tunnel_cloudflared.sync[0].id}.cfargotunnel.com"
  proxied = true
  ttl     = 1
  comment = "${var.app} staging (${var.app} account): zero-cache only"
  # The URL exists only after its Access application and the tunnel's rules do.
  depends_on = [
    cloudflare_zero_trust_access_application.sync,
    cloudflare_zero_trust_tunnel_cloudflared_config.sync,
  ]
}

data "cloudflare_zero_trust_tunnel_cloudflared_token" "sync" {
  count      = local.sync_on ? 1 : 0
  account_id = var.stage.cloudflare_account_id
  tunnel_id  = cloudflare_zero_trust_tunnel_cloudflared.sync[0].id
}

# The connector's token, in the app's account, where its task's execution role reads it.
resource "aws_secretsmanager_secret" "sync_tunnel" {
  count                   = local.sync_on ? 1 : 0
  provider                = aws.app
  name                    = "${var.app}/nonprod/sync-tunnel"
  description             = "Connector token for the ${var.app}-stage-sync Cloudflare tunnel only (ejc3/aws modules/app-account); key TUNNEL_TOKEN"
  recovery_window_in_days = 7
}
resource "aws_secretsmanager_secret_version" "sync_tunnel" {
  count         = local.sync_on ? 1 : 0
  provider      = aws.app
  secret_id     = aws_secretsmanager_secret.sync_tunnel[0].id
  secret_string = jsonencode({ TUNNEL_TOKEN = data.cloudflare_zero_trust_tunnel_cloudflared_token.sync[0].token })
}
