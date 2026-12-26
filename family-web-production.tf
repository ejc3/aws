# Family's production website: the Worker `family-web` (dolphin-labs apps/family/web/wrangler.production.jsonc), which the
# jumpbox puts up by hand (web/scripts/production-release.sh there), and its two names. Everything is off.
#
# In this order, each a change of one switch, after the Worker has been put up once:
#   1. trial    https://family-try.dolphin-labs.dev reaches it.
#   2. named    a route sends https://family.dolphin-labs.dev to it, in front of the public-pages Worker's custom domain
#               (family-stage-public.tf), which stays as it is. Needs /about among the public pages there.
#   3. open     the whole name is open (family-stage-public.tf). The owner's step, with the server's addresses
#               (family-production-public.tf) and the visitor's address signed towards the API and the key service.
# Back: the same switches, last first.

locals {
  family_web_production_trial = false
  family_web_production_named = false
  # The owner's go, in a change of its own.
  family_web_production_open = false
  # Set by hand in the change that turns `open` on: VISITOR_KEYS on the key service, visitor_address and family-visitor on
  # the API, and the Worker's two visitor keys are in place: scripts/family-prod-visitor-keys.sh gives each to its two sides.
  family_web_production_visitor_keys = false

  family_web_production_worker = "family-web"
}

resource "cloudflare_workers_custom_domain" "family_web_trial" {
  count      = local.family_web_production_trial ? 1 : 0
  account_id = var.cloudflare_account_id
  zone_id    = var.dolphin_zone_id
  hostname   = "family-try.dolphin-labs.dev"
  service    = local.family_web_production_worker
}

resource "cloudflare_workers_route" "family_web" {
  count   = local.family_web_production_named ? 1 : 0
  zone_id = var.dolphin_zone_id
  pattern = "${local.family_stage_public_hostname}/*"
  script  = local.family_web_production_worker

  lifecycle {
    precondition {
      condition     = contains(keys(local.family_stage_public_digests), "about")
      error_message = "The About page must be one of the public pages first (family-stage-public.tf)."
    }
  }
  depends_on = [cloudflare_zero_trust_access_application.family_stage_public_host]
}
