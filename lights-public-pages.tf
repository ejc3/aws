# lights-public-pages.tf
#
# The Lights app's privacy policy and support page must be open to anyone: App Store Connect requires a
# privacy policy URL and a support URL, App Review opens them, and the app links to them from Control's
# About. The Lights site Worker serves both as complete, self-contained HTML (inline styles, no scripts,
# no same-site assets: constellation apps/lights-web, docs/LIGHTS.md "Public pages", checked by
# pages.test.mjs), so bypassing Access for exactly these two paths exposes nothing else.
#
# A more specific path application wins over the hostname's (constellation-stage-smoke.tf), as
# lights-signin.tf's /api/v1/* does. When a production Lights host exists, its pages move with it.
locals {
  lights_public_pages = [
    "${local.lights_stage_hostname}/privacy",
    "${local.lights_stage_hostname}/support",
  ]
}

resource "cloudflare_zero_trust_access_policy" "lights_public_pages" {
  account_id = var.cloudflare_account_id
  name       = "Lights staging: the privacy policy and support pages (public)"
  decision   = "bypass"
  include    = [{ everyone = {} }]
}

resource "cloudflare_zero_trust_access_application" "lights_public_pages" {
  account_id   = var.cloudflare_account_id
  name         = "Lights staging: privacy and support pages"
  type         = "self_hosted"
  domain       = local.lights_public_pages[0]
  destinations = [for uri in local.lights_public_pages : { type = "public", uri = uri }]

  policies = [
    {
      id         = cloudflare_zero_trust_access_policy.lights_public_pages.id
      precedence = 1
    },
  ]
}
