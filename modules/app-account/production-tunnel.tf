variable "production_tunnel" {
  type = object({
    cloudflare_account_id = string
    hostname              = string
    api_port              = number
    sync_port             = number
  })
  default = null

  validation {
    condition     = var.production_tunnel == null || var.stage == null
    error_message = "The production tunnel belongs in its own app account."
  }
}

locals {
  production_tunnel_on = var.production_tunnel != null
  production_ingress_pointer = local.production_tunnel_on ? {
    hostname           = var.production_tunnel.hostname
    tunnel_secret_name = aws_secretsmanager_secret.production_tunnel[0].name
  } : null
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
    ingress = [
      {
        hostname = var.production_tunnel.hostname
        path     = "^/family/v1/"
        service  = "http://localhost:${var.production_tunnel.api_port}"
      },
      {
        hostname = var.production_tunnel.hostname
        path     = "^/healthz$"
        service  = "http://localhost:${var.production_tunnel.api_port}"
      },
      {
        hostname = var.production_tunnel.hostname
        path     = "^/family/(native|zero)/"
        service  = "http_status:404"
      },
      {
        hostname = var.production_tunnel.hostname
        service  = "http://localhost:${var.production_tunnel.sync_port}"
      },
      { service = "http_status:404" },
    ]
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
