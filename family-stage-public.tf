# This custom domain serves three standalone HTML documents: privacy and support for App Store Connect, and the
# about page, which says what Family is and who sends its mail.
# Cloudflare Access public destination paths also match descendants. The dedicated
# Worker tests the hostname and exact path before selecting a document. It has
# neither a binding to the Family application nor an upstream origin.
locals {
  family_stage_public_hostname = "family.dolphin-labs.dev"
  # Generated in the private Family app by its export:public command. The two
  # digests are checked before Terraform includes any document in the Worker.
  family_stage_public_commit = "7474f465cb7f7f1fa2e2cc3c68964461237f51e2"
  family_stage_public_digests = {
    about   = "412db278a7bfe937ac8fbe56243a156fd6707a512155bfed045efc2e2c0a81d4"
    privacy = "d92fa98f8a253e394da0a58d3738df200ba30290f7deb6d14a52e52b4a7e8569"
    support = "5657f516cc8433f4f71c48196f6036cc5fb51b2e119d1efa7b356c1e6f976a82"
  }
  family_stage_public_html = {
    for name, page in data.github_repository_file.family_public_page : "/${name}/" => page.content
  }
}

data "github_repository_file" "family_public_page" {
  provider   = github.dolphin_labs_ci
  for_each   = local.family_stage_public_digests
  repository = local.dolphin_labs_ci_repository
  branch     = local.family_stage_public_commit
  file       = "apps/family/web/legal-release/${each.key}.html"

  lifecycle {
    postcondition {
      condition     = sha256(self.content) == each.value
      error_message = "The Family ${each.key} document differs from its reviewed release digest."
    }
  }
}

resource "cloudflare_zero_trust_access_policy" "family_stage_public_pages" {
  account_id = var.cloudflare_account_id
  name       = "Family privacy and support pages (public)"
  decision   = "bypass"

  include = [{
    everyone = {}
  }]
}

resource "cloudflare_zero_trust_access_application" "family_stage_public_pages" {
  account_id = var.cloudflare_account_id
  name       = "Family privacy and support pages (public)"
  type       = "self_hosted"
  domain     = "${local.family_stage_public_hostname}/privacy"

  # Without the trailing slash, so /privacy reaches the Worker too (which redirects it to /privacy/) instead of the
  # host's login. Access matches the path and what is under it; the Worker serves only the exact documents.
  destinations = [
    for name in keys(local.family_stage_public_digests) : { type = "public", uri = "${local.family_stage_public_hostname}/${name}" }
  ]

  policies = [
    {
      id         = cloudflare_zero_trust_access_policy.family_stage_public_pages.id
      precedence = 1
    },
  ]
  # The custom host starts behind Access. Verify these bytes with a service token
  # before applying the narrower public application.
  depends_on = [cloudflare_workers_custom_domain.family_stage_public]
}

resource "cloudflare_zero_trust_access_application" "family_stage_public_host" {
  account_id       = var.cloudflare_account_id
  name             = "Family public information (protected host)"
  type             = "self_hosted"
  domain           = local.family_stage_public_hostname
  session_duration = "24h"

  destinations = [
    { type = "public", uri = local.family_stage_public_hostname },
  ]

  # The same as cloudflare_zero_trust_access_application.workers_stage while family_web_production_open is off; on, the
  # pages' bypass policy (family-web-production.tf). Declared either way, never left out: an application with no policy
  # attached lets every request through.
  policies = local.family_web_production_open ? [
    {
      id         = cloudflare_zero_trust_access_policy.family_stage_public_pages.id
      precedence = 1
    },
    ] : [
    {
      id         = cloudflare_zero_trust_access_policy.cc_games_allowed.id
      precedence = 1
    },
    {
      id         = cloudflare_zero_trust_access_policy.cc_games_service.id
      precedence = 2
    },
    {
      id         = cloudflare_zero_trust_access_policy.workers_stage_agents.id
      precedence = 3
    },
  ]

  lifecycle {
    precondition {
      condition = !local.family_web_production_open || (
        local.family_web_production_named &&
        local.family_web_production_visitor_keys &&
        local.family_production_public_enabled
      )
      error_message = "Open needs the name (named), the visitor keys, and family_production_public_enabled."
    }
  }
}

resource "cloudflare_workers_script" "family_public_pages" {
  account_id         = var.cloudflare_account_id
  script_name        = "family-public-pages"
  main_module        = "worker.mjs"
  compatibility_date = "2026-10-01"
  content = join("\n", [
    file("${path.module}/workers/family-public-pages/worker.mjs"),
    "export default familyPublicPages(${jsonencode(local.family_stage_public_hostname)}, ${jsonencode(local.family_stage_public_html)});",
  ])
}

resource "cloudflare_workers_script_subdomain" "family_public_pages" {
  account_id       = var.cloudflare_account_id
  script_name      = cloudflare_workers_script.family_public_pages.script_name
  enabled          = false
  previews_enabled = false
}

resource "cloudflare_workers_custom_domain" "family_stage_public" {
  account_id = var.cloudflare_account_id
  zone_id    = var.dolphin_zone_id
  hostname   = local.family_stage_public_hostname
  service    = cloudflare_workers_script.family_public_pages.script_name
  depends_on = [
    cloudflare_zero_trust_access_application.family_stage_public_host,
    cloudflare_workers_script_subdomain.family_public_pages,
  ]
}

output "family_public_urls" {
  description = "Family's public pages: about, and the privacy policy and support URLs for App Store Connect"
  value = {
    about   = "https://${local.family_stage_public_hostname}/about/"
    privacy = "https://${local.family_stage_public_hostname}/privacy/"
    support = "https://${local.family_stage_public_hostname}/support/"
  }
}
