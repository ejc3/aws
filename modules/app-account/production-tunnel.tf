variable "production_tunnel" {
  type = object({
    cloudflare_account_id = string
    hostname              = string
    api_port              = number
    api_path_regex        = string
    denied_path_regex     = string
    sync_port             = number
    # An address of the sync server's own, with a tunnel and a connector of its own (production-sync.tf). The first tunnel then
    # carries the API alone. Without it, sync goes through the first.
    sync_hostname = optional(string)
  })
  default = null

  validation {
    condition     = var.production_tunnel == null || var.stage == null
    error_message = "The production tunnel belongs in its own app account."
  }
  validation {
    condition     = try(var.production_tunnel.sync_hostname, null) == null ? true : var.production_tunnel.sync_hostname != var.production_tunnel.hostname
    error_message = "production_tunnel.sync_hostname is an address of its own, and not the API's."
  }
}

locals {
  production_tunnel_on = var.production_tunnel != null
  # The rules below read a path as it is written, so only a path in its plain form gets to them: with a "." or ".." for a segment, or a
  # backslash, it is a 404. The sync server's own rules need no such rule, since each names one whole path.
  not_plain_path_regex = "(^|/)\\.\\.?(/|$)|\\\\"
  production_ingress_pointer = local.production_tunnel_on ? merge({
    hostname           = var.production_tunnel.hostname
    tunnel_secret_name = aws_secretsmanager_secret.production_tunnel[0].name
    }, local.production_sync_on ? {
    sync_hostname           = var.production_tunnel.sync_hostname
    sync_tunnel_secret_name = aws_secretsmanager_secret.production_sync_tunnel[0].name
  } : {}) : null
}

resource "cloudflare_zero_trust_tunnel_cloudflared" "production" {
  count      = local.production_tunnel_on ? 1 : 0
  account_id = var.production_tunnel.cloudflare_account_id
  name       = var.app
  config_src = "cloudflare"
}

resource "cloudflare_zero_trust_tunnel_cloudflared_config" "production" {
  count      = local.production_tunnel_on ? 1 : 0
  account_id = var.production_tunnel.cloudflare_account_id
  tunnel_id  = cloudflare_zero_trust_tunnel_cloudflared.production[0].id

  config = {
    ingress = concat([
      {
        hostname = var.production_tunnel.hostname
        path     = local.not_plain_path_regex
        service  = "http_status:404"
      },
      {
        hostname = var.production_tunnel.hostname
        path     = var.production_tunnel.api_path_regex
        service  = "http://localhost:${var.production_tunnel.api_port}"
      },
      {
        hostname = var.production_tunnel.hostname
        path     = var.production_tunnel.denied_path_regex
        service  = "http_status:404"
      },
      ], local.production_sync_on ? [] : [{
        hostname = var.production_tunnel.hostname
        path     = local.sync_path_regex
        service  = "http://localhost:${var.production_tunnel.sync_port}"
      }], [
      { service = "http_status:404" },
    ])
  }
}

data "cloudflare_zero_trust_tunnel_cloudflared_token" "production" {
  count      = local.production_tunnel_on ? 1 : 0
  account_id = var.production_tunnel.cloudflare_account_id
  tunnel_id  = cloudflare_zero_trust_tunnel_cloudflared.production[0].id
}

resource "aws_secretsmanager_secret" "production_tunnel" {
  count                   = local.production_tunnel_on ? 1 : 0
  provider                = aws.app
  name                    = "${var.app}/prod/tunnel"
  description             = "Connector token for the ${var.app} production tunnel. Key TUNNEL_TOKEN."
  recovery_window_in_days = 7
}

resource "aws_secretsmanager_secret_version" "production_tunnel" {
  count         = local.production_tunnel_on ? 1 : 0
  provider      = aws.app
  secret_id     = aws_secretsmanager_secret.production_tunnel[0].id
  secret_string = jsonencode({ TUNNEL_TOKEN = data.cloudflare_zero_trust_tunnel_cloudflared_token.production[0].token })
}
