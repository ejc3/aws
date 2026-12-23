# The app's staging host: one remote-managed tunnel to the app's task (its connector runs there,
# with the token modules/app-account writes into the app's account), one hostname, and Access. As astryx-stage.tf:
# the sign-in path is behind Access; the API's own paths bypass it (the API checks its own tokens);
# zero-cache, when there is one, gets the sync connection and nothing else; every other path is a 404.
# Nothing here is in AWS, so the host outlives the account its task runs in.

locals {
  login_path = "${var.stage.hostname}${var.stage.login_path}"
}

resource "cloudflare_zero_trust_access_application" "login" {
  account_id       = var.stage.cloudflare_account_id
  name             = "${var.ou_name} staging sign-in"
  type             = "self_hosted"
  domain           = local.login_path
  destinations     = [{ type = "public", uri = local.login_path }]
  session_duration = "12h"
  allowed_idps     = var.stage.idp_ids
  policies         = [for i, id in var.stage.login_policy_ids : { id = id, precedence = i + 1 }]
}

resource "cloudflare_zero_trust_access_policy" "public" {
  account_id = var.stage.cloudflare_account_id
  name       = "${var.ou_name} staging (public; the API's own token)"
  decision   = "bypass"
  include    = [{ everyone = {} }]
}

resource "cloudflare_zero_trust_access_application" "public" {
  account_id   = var.stage.cloudflare_account_id
  name         = "${var.ou_name} staging (public; the API's own token)"
  type         = "self_hosted"
  domain       = var.stage.hostname
  destinations = [{ type = "public", uri = var.stage.hostname }]
  policies     = [{ id = cloudflare_zero_trust_access_policy.public.id, precedence = 1 }]
}

resource "cloudflare_zero_trust_tunnel_cloudflared" "stage" {
  account_id = var.stage.cloudflare_account_id
  name       = "${var.app}-stage"
  config_src = "cloudflare"
}

resource "cloudflare_zero_trust_tunnel_cloudflared_config" "stage" {
  account_id = var.stage.cloudflare_account_id
  tunnel_id  = cloudflare_zero_trust_tunnel_cloudflared.stage.id
  config = {
    ingress = concat(
      [
        {
          # The sign-in: behind Access, and the connector checks the Access token too.
          hostname = var.stage.hostname
          path     = "^${replace(var.stage.login_path, ".", "\\.")}"
          service  = "http://localhost:${var.stage.api_port}"
          origin_request = {
            access = {
              required  = true
              team_name = var.stage.team_name
              aud_tag   = [cloudflare_zero_trust_access_application.login.aud]
            }
          }
        },
        {
          hostname = var.stage.hostname
          path     = var.stage.api_path_regex
          service  = "http://localhost:${var.stage.api_port}"
        },
      ],
      var.stage.zero_port == null ? [] : [{
        hostname = var.stage.hostname
        path     = local.sync_path_regex
        service  = "http://localhost:${var.stage.zero_port}"
      }],
      [{ service = "http_status:404" }],
    )
  }
}

resource "cloudflare_dns_record" "stage" {
  zone_id = var.stage.zone_id
  name    = var.stage.hostname
  type    = "CNAME"
  content = "${cloudflare_zero_trust_tunnel_cloudflared.stage.id}.cfargotunnel.com"
  proxied = true
  ttl     = 1
  comment = "${var.app} staging (${var.app} account); ${var.stage.login_path} behind Access"
  # The URL exists only after its Access applications and the tunnel's rules do.
  depends_on = [
    cloudflare_zero_trust_access_application.login,
    cloudflare_zero_trust_access_application.public,
    cloudflare_zero_trust_tunnel_cloudflared_config.stage,
  ]
}

data "cloudflare_zero_trust_tunnel_cloudflared_token" "stage" {
  account_id = var.stage.cloudflare_account_id
  tunnel_id  = cloudflare_zero_trust_tunnel_cloudflared.stage.id
}
