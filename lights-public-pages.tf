# lights-public-pages.tf
#
# The Lights app's privacy policy and support page must be open to anyone: App Store Connect requires a
# privacy policy URL and a support URL, App Review opens them, and the app links to them from Control's
# About. The Lights site Worker serves both as complete, self-contained HTML (inline styles, no scripts,
# no same-site assets: constellation apps/lights-web, docs/LIGHTS.md "Public pages", checked by
# pages.test.mjs), so bypassing Access for exactly these two paths exposes nothing else.
#
# And the public visitor page, /v/* (#1181): a house owner turns on a secret link, /v/<32 hex>, and its
# routes (/state, /watch, /ask, /song/<key>) under it. Every /v route answers the same 404 unless the link
# is one the owner turned on; the page is off by default, rate limited in the Worker, and carries no
# house name, address or account. The Worker is that gate, as its own token is on /api/v1/*.
#
# A more specific path application wins over the hostname's (constellation-stage-smoke.tf), as
# lights-signin.tf's /api/v1/* does. When a production Lights host exists, its pages move with it.
#
# And, by an application of its own at the end, the app's association file, which Apple's servers fetch and which can't sign in at Access
# (dolphin-labs apps/lights/web/worker/exchange.ts, `appSite`). It says that one address of the site, where a claim of an old sign-in ends, is
# our app's, and holds the app's public identifier and nothing else. Access matches a path and what is under it; the Worker answers this one
# exactly, and only once Dolphin Accounts are on there.
locals {
  lights_public_pages = [
    "${local.lights_stage_hostname}/privacy",
    "${local.lights_stage_hostname}/support",
    "${local.lights_stage_hostname}/v/*",
  ]
}

resource "cloudflare_zero_trust_access_policy" "lights_public_pages" {
  account_id = var.cloudflare_account_id
  name       = "Lights staging: the privacy policy, support and visitor pages (public)"
  decision   = "bypass"
  include    = [{ everyone = {} }]
}

resource "cloudflare_zero_trust_access_application" "lights_public_pages" {
  account_id   = var.cloudflare_account_id
  name         = "Lights staging: privacy, support and visitor pages"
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

locals {
  lights_stage_app_site = "${local.lights_stage_hostname}/.well-known/apple-app-site-association"
}

resource "cloudflare_zero_trust_access_policy" "lights_stage_app_site" {
  account_id = var.cloudflare_account_id
  name       = "Lights staging: the app's association file (public)"
  decision   = "bypass"
  include    = [{ everyone = {} }]
}

resource "cloudflare_zero_trust_access_application" "lights_stage_app_site" {
  account_id   = var.cloudflare_account_id
  name         = "Lights staging: the app's association file (public)"
  type         = "self_hosted"
  domain       = local.lights_stage_app_site
  destinations = [{ type = "public", uri = local.lights_stage_app_site }]

  policies = [
    {
      id         = cloudflare_zero_trust_access_policy.lights_stage_app_site.id
      precedence = 1
    },
  ]
  # The rest of the host is behind Access before this is not.
  depends_on = [cloudflare_zero_trust_access_application.lights_stage_smoke]
}
