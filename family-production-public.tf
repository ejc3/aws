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
# THE RATE LIMIT is a second fence in front of the sign-in calls. The app has limits of its own for each address and account. Cloudflare's
# Free plan has ONE such rule for a zone, by path alone, over 10 s. So it is this zone's rule for all its projects: the next that needs
# one adds its path to the expression. Only Family has these paths. Its staging has them too, and gets the same limit.
#
# THE WEBSITE'S SIGN-IN, before there is one in production: its Worker calls these paths itself for everybody who signs in there. The website's
# host, family.dolphin-labs.dev, is in this zone too. Whether the limit then counts the visitor's address or one that all of them share isn't
# documented, and this plan has no field to tell a Worker's calls apart. So it is tried first (README), and if they share one, the
# website goes another way to the API or the limit changes.
#
# TO CLOSE AGAIN: the switch off. The records go, and Family can't be reached from outside within minutes. Nothing is lost.
#
# CREDENTIAL: the rate limit needs Zone WAF write on dolphin-labs.dev for the provider token, as cc-games.org has. The DNS records and
# the Access applications need nothing new.

locals {
  # The owner's go, in a change of its own. The outside watcher's production targets hang on it too.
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
  # Before its own record, the name leads to the previews' tunnel, which must never be public.
  depends_on = [cloudflare_dns_record.family_production]
}

# A sign-in is two or three calls, and an app that starts makes one or two more. 60 in 10 s from one address leaves room for many
# phones behind one carrier's address, and is far below a script.
resource "cloudflare_ruleset" "family_production_sign_in_limit" {
  count       = local.family_production_public_enabled ? 1 : 0
  zone_id     = var.dolphin_zone_id
  name        = "dolphin-labs.dev rate limiting"
  description = "The zone's one rate-limiting rule (family-production-public.tf)"
  kind        = "zone"
  phase       = "http_ratelimit"

  rules = [
    {
      ref         = "family_sign_in_per_address"
      description = "Family's sign-in calls: at most 60 requests per address in 10 s"
      expression  = "(starts_with(http.request.uri.path, \"/family/v1/native/\"))"
      action      = "block"
      ratelimit = {
        characteristics     = ["ip.src", "cf.colo.id"]
        period              = 10
        requests_per_period = 60
        mitigation_timeout  = 10
      }
      enabled = true
    },
  ]
}
