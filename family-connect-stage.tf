# family-connect-stage.tf
#
# The staging host of Family's connection Worker (dolphin-labs-hq/dolphin-labs docs/family/MAPS.md): the one part of Family that
# holds another service's tokens. Dolphin Maps' staging copy is the first service. The production host is family-connect.tf.
#
#   https://family-connect-stage.dolphin-labs.dev/maps/callback  <- the person's browser, sent back by Maps after they agreed
#   https://family-connect-stage.dolphin-labs.dev/maps/ended     <- Maps' server: "this connection ended", signed by Maps
#
# Those two paths skip Access: a browser that comes back from another site, and Maps' server, have no session here. The Worker
# does its own checks. A return needs the random state the Worker made, and gets nothing until the same person finishes it signed
# in to Family. The other call needs Maps' signature. Everything else on the host stays behind Access, as every staging Worker
# does. Access also matches what is under a path, so the Worker serves these exact paths alone.
#
# No secret is here. The Worker's own (its client secret at Maps, its token for Maps' staging copy) come in changes of their own.
#
# ONE SWITCH, false: the Worker does not exist yet. Turn it on once dolphin-labs has deployed it, with workers_dev and
# preview_urls false, so that this host is its only address. Off again, it removes the public paths first, then the hostname.

locals {
  family_connect_stage_routed   = false
  family_connect_stage_worker   = "family-connect-stage"
  family_connect_stage_hostname = "family-connect-stage.dolphin-labs.dev"
  family_connect_stage_public   = ["maps/callback", "maps/ended"]
}

# The whole host first, so that it never answers without Access in front of it.
resource "cloudflare_zero_trust_access_application" "family_connect_stage_host" {
  count            = local.family_connect_stage_routed ? 1 : 0
  account_id       = var.cloudflare_account_id
  name             = "Family connections staging (protected host)"
  type             = "self_hosted"
  domain           = local.family_connect_stage_hostname
  session_duration = "24h"

  destinations = [
    { type = "public", uri = local.family_connect_stage_hostname },
  ]

  # Declared here, never left out: an application with no policy attached lets every request through.
  policies = [
    { id = cloudflare_zero_trust_access_policy.cc_games_allowed.id, precedence = 1 },
    { id = cloudflare_zero_trust_access_policy.workers_stage_agents.id, precedence = 2 },
  ]
}

# The Worker's own URLs, workers.dev and previews, held off once routed: Access covers the hostname above and not those.
# dolphin-labs' deploy keeps them off as well; this puts back what a dashboard change or another holder of the deploy token turns on.
import {
  for_each = local.family_connect_stage_routed ? toset([local.family_connect_stage_worker]) : toset([])
  to       = cloudflare_workers_script_subdomain.family_connect_stage[each.key]
  id       = "${var.cloudflare_account_id}/${each.key}"
}

resource "cloudflare_workers_script_subdomain" "family_connect_stage" {
  for_each         = local.family_connect_stage_routed ? toset([local.family_connect_stage_worker]) : toset([])
  account_id       = var.cloudflare_account_id
  script_name      = each.key
  enabled          = false
  previews_enabled = false
}

resource "cloudflare_workers_custom_domain" "family_connect_stage" {
  count      = local.family_connect_stage_routed ? 1 : 0
  account_id = var.cloudflare_account_id
  zone_id    = var.dolphin_zone_id
  hostname   = local.family_connect_stage_hostname
  service    = local.family_connect_stage_worker
  depends_on = [
    cloudflare_zero_trust_access_application.family_connect_stage_host,
    cloudflare_workers_script_subdomain.family_connect_stage,
  ]
}

resource "cloudflare_zero_trust_access_policy" "family_connect_stage_public" {
  count      = local.family_connect_stage_routed ? 1 : 0
  account_id = var.cloudflare_account_id
  name       = "Family connections staging (Maps' return and its signed call)"
  decision   = "bypass"

  include = [{
    everyone = {}
  }]
}

resource "cloudflare_zero_trust_access_application" "family_connect_stage_public" {
  count      = local.family_connect_stage_routed ? 1 : 0
  account_id = var.cloudflare_account_id
  name       = "Family connections staging (Maps' return and its signed call)"
  type       = "self_hosted"
  domain     = "${local.family_connect_stage_hostname}/${local.family_connect_stage_public[0]}"

  destinations = [
    for path in local.family_connect_stage_public : { type = "public", uri = "${local.family_connect_stage_hostname}/${path}" }
  ]

  policies = [
    { id = cloudflare_zero_trust_access_policy.family_connect_stage_public[0].id, precedence = 1 },
  ]

  depends_on = [cloudflare_workers_custom_domain.family_connect_stage]
}

output "family_connect_stage" {
  description = "Family's connection Worker on staging: the two addresses Dolphin Maps is given, null until family_connect_stage_routed"
  value = local.family_connect_stage_routed ? {
    callback = "https://${local.family_connect_stage_hostname}/maps/callback"
    ended    = "https://${local.family_connect_stage_hostname}/maps/ended"
  } : null
}
