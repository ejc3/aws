# The sync server's (zero-cache's) own way in, in production: a second tunnel, whose connector runs in the same task as the sync
# server. Whatever reaches a tunnel goes to any of its connectors, so one tunnel can't serve two tasks, and the API and sync are two so that a
# release of one doesn't interrupt the other. Staging has the same (stage-sync.tf), beside the older way that apps already installed there still
# use. Production has no such app, so its first tunnel doesn't carry sync at all once this one is there.
#
# It carries two paths and nothing else: the connection that every Zero client opens, and "/", for the check from outside AWS: 200
# and one word once sync serves, and no answer before that. The rest is refused here, whoever would serve it: /keepalive and
# /statz are the sync server's own.
#
# No DNS record and no Access application here, as for the first tunnel: opening an address is a change of its own.

locals {
  production_sync_on = local.production_tunnel_on && try(var.production_tunnel.sync_hostname, null) != null
}

resource "cloudflare_zero_trust_tunnel_cloudflared" "production_sync" {
  count      = local.production_sync_on ? 1 : 0
  account_id = var.production_tunnel.cloudflare_account_id
  name       = "${var.app}-sync"
  config_src = "cloudflare"
}

resource "cloudflare_zero_trust_tunnel_cloudflared_config" "production_sync" {
  count      = local.production_sync_on ? 1 : 0
  account_id = var.production_tunnel.cloudflare_account_id
  tunnel_id  = cloudflare_zero_trust_tunnel_cloudflared.production_sync[0].id

  config = {
    ingress = [
      {
        hostname = var.production_tunnel.sync_hostname
        path     = local.sync_path_regex
        service  = "http://localhost:${var.production_tunnel.sync_port}"
      },
      {
        hostname = var.production_tunnel.sync_hostname
        path     = "^/$"
        service  = "http://localhost:${var.production_tunnel.sync_port}"
      },
      { service = "http_status:404" },
    ]
  }
}

data "cloudflare_zero_trust_tunnel_cloudflared_token" "production_sync" {
  count      = local.production_sync_on ? 1 : 0
  account_id = var.production_tunnel.cloudflare_account_id
  tunnel_id  = cloudflare_zero_trust_tunnel_cloudflared.production_sync[0].id
}

# The connector's token, in the app's account, where the sync task's execution role reads it.
resource "aws_secretsmanager_secret" "production_sync_tunnel" {
  count                   = local.production_sync_on ? 1 : 0
  provider                = aws.app
  name                    = "${var.app}/prod/sync-tunnel"
  description             = "Connector token for the ${var.app}-sync Cloudflare tunnel only (ejc3/aws modules/app-account). Key TUNNEL_TOKEN."
  recovery_window_in_days = 7
}

resource "aws_secretsmanager_secret_version" "production_sync_tunnel" {
  count         = local.production_sync_on ? 1 : 0
  provider      = aws.app
  secret_id     = aws_secretsmanager_secret.production_sync_tunnel[0].id
  secret_string = jsonencode({ TUNNEL_TOKEN = data.cloudflare_zero_trust_tunnel_cloudflared_token.production_sync[0].token })
}
