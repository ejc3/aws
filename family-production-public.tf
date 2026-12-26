# Opens Family's production to the internet: the two public addresses, and what stands in front of them at Cloudflare.
#
# THE PUBLIC LAUNCH IS THE OWNER'S (W7 of dolphin-labs docs/family/PRODUCTION.md, and every line of dolphin-labs #8192). Until
# family_production_public_enabled below is true, nothing here exists: the tunnels (family-production-ingress.tf) run without
# an address, and the names fall to the zone's `*` record, which is behind the previews' sign-in.
#
#   https://family-api.dolphin-labs.dev    the API, through its tunnel's own list of paths
#   https://family-live.dolphin-labs.dev   the sync connection, through the second tunnel's
#
# WHY A BYPASS APPLICATION EACH (decided on dolphin-labs #3630): the previews' Access application covers *.dolphin-labs.dev. The
# phones have no Cloudflare sign-in to show, only the app's own token, which the API and the sync server check on every
# request. Cloudflare takes the most exact application, so one for exactly these two hosts lets them through, and every other name stays
# behind the previews' sign-in. Each is made after its host's own record: before that, the name still leads to the previews.
#
# THE RATE LIMIT is a second fence in front of the sign-in calls. The app's own limits, for each account and network, stand behind it. Cloudflare's
# Free plan has ONE such rule for a zone, by path alone, over 10 s. So it is this zone's rule for all its projects: the next that needs
# one adds its path to the expression. Only Family has these paths. Its staging has them too, and gets the same limit.
#
# THE WEBSITE signs people in through its Worker, which calls these paths for all its visitors, so they can share one count. Staging's does from
# the day of the switch, which is plenty for a test site. Production's gets a path of its own, served only with the
# Worker's signature, before its sign-in opens (README).
#
# TO CLOSE AGAIN: the switch off, then the app's tasks stopped. Without the records nobody new gets in, but a connection that is open may last
# until the sync server stops. Nothing is lost.
#
# CREDENTIAL: the rate limit needs Zone WAF write on dolphin-labs.dev for the provider token, as cc-games.org has. The DNS records and
# the Access applications need nothing new.

# A LIMIT ON NEW CONNECTIONS FOR THE SYNC ADDRESS shares that one rule, with a switch of its own, for staging first. While it
# is on, the one threshold is 300 requests per address in 10 s for both kinds of path, not 60: a large household behind one
# address that comes back after a release must pass (40 devices, each trying a few times in 10 s). The rule is the whole zone's: once
# production is open it limits production's sync address too, and production's sign-in calls then stand at 300 as well. Other
# projects on this zone with the same path get the same limit. Both kinds of path share one count for each address, so a burst of
# new connections can also get sign-in calls from that address a 429 for 10 s.

locals {
  family_sync_limit_enabled = false

  family_rate_limit_on = local.family_production_public_enabled || local.family_sync_limit_enabled
  family_rate_limit_paths = concat(
    ["(starts_with(http.request.uri.path, \"/family/v1/native/\"))"],
    local.family_sync_limit_enabled ? ["(starts_with(http.request.uri.path, \"/sync/v\"))"] : [],
  )
  family_rate_limit_requests = local.family_sync_limit_enabled ? 300 : 60

  # The owner's go, in a change of its own.
  family_production_public_enabled = false

  family_production_public_hosts = local.family_production_public_enabled ? {
    api  = { host = local.family_production_api_host, tunnel = module.family_prod_account.production_tunnels.api, what = "the API" }
    sync = { host = local.family_production_sync_host, tunnel = module.family_prod_account.production_tunnels.sync, what = "the sync connection" }
  } : {}
}

resource "cloudflare_dns_record" "family_production" {
  for_each = local.family_production_public_hosts
  zone_id  = var.dolphin_zone_id
  name     = each.value.host
  type     = "CNAME"
  content  = "${each.value.tunnel}.cfargotunnel.com"
  proxied  = true
  ttl      = 1
  comment  = "Family production: ${each.value.what} (family-production-public.tf)"

  lifecycle {
    precondition {
      condition     = each.value.tunnel != null
      error_message = "Turn on family_production_tunnel_enabled first: an address needs its tunnel."
    }
  }
  # The fence stands before the way is open.
  depends_on = [cloudflare_ruleset.family_production_sign_in_limit]
}

resource "cloudflare_zero_trust_access_policy" "family_production_public" {
  count      = local.family_production_public_enabled ? 1 : 0
  account_id = var.cloudflare_account_id
  name       = "Family production: the app's own token, no Cloudflare sign-in"
  decision   = "bypass"

  include = [{
    everyone = {}
  }]
}

resource "cloudflare_zero_trust_access_application" "family_production_public" {
  for_each     = local.family_production_public_hosts
  account_id   = var.cloudflare_account_id
  name         = "Family production: ${each.value.what} (public)"
  type         = "self_hosted"
  domain       = each.value.host
  destinations = [{ type = "public", uri = each.value.host }]

  policies = [
    { id = cloudflare_zero_trust_access_policy.family_production_public[0].id, precedence = 1 },
  ]
  # Before its own record, the name leads to the previews' tunnel, which must never be public. README has what to look at there first.
  depends_on = [cloudflare_dns_record.family_production]
}

# A sign-in is two or three calls, and an app that starts makes one or two more. 60 in 10 s from one address leaves room for many
# phones behind one carrier's address, and is far below a script.
resource "cloudflare_ruleset" "family_production_sign_in_limit" {
  count       = local.family_rate_limit_on ? 1 : 0
  zone_id     = var.dolphin_zone_id
  name        = "dolphin-labs.dev rate limiting"
  description = "The zone's one rate-limiting rule (family-production-public.tf)"
  kind        = "zone"
  phase       = "http_ratelimit"

  rules = [
    {
      ref         = "family_sign_in_per_address"
      description = "Family's sign-in calls, and its sync address once switched on: at most ${local.family_rate_limit_requests} requests per address in 10 s"
      expression  = join(" or ", local.family_rate_limit_paths)
      action      = "block"
      ratelimit = {
        characteristics     = ["ip.src", "cf.colo.id"]
        period              = 10
        requests_per_period = local.family_rate_limit_requests
        mitigation_timeout  = 10
      }
      enabled = true
    },
  ]
}
