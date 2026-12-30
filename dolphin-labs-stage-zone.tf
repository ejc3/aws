# dolphin-labs-stage-zone.tf
#
# dolphin-labs-stage on a real zone, and a zone-analytics read for dolphin-labs' production check
# (dolphin-labs-hq/dolphin-labs#3501).
#
# 1. A hostname on dolphin-labs.dev for the staging Worker. The Worker's data-centre cache (the Cache API,
#    `caches.default`) does nothing on workers.dev, so staging there never exercises it: dolphin-labs#3507's edge cache
#    passed every test and staging check and first ran its data-centre tier in production. On a custom domain staging
#    runs it as production does, in a zone of its own (no copy is shared with production's). The host sits behind
#    Access like the workers.dev one: a hostname-level application with the same policies as
#    dolphin_labs_stage_check (dolphin-labs-stage-check.tf), so the agents' and the CI's service tokens open it and
#    nobody else. Wrangler never routes the Worker (the deploy token has no routes), so this domain outlives each deploy.
#
#    The Worker ahead of the site's, dolphin-front-stage (dolphin-labs#13103), has a hostname of its own beside it, gated
#    the same way, so that a page can be read through it and without it at the same moment. It hands on to
#    dolphin-labs-stage over a service binding and has no workers.dev address.
#
# 2. CLOUDFLARE_ANALYTICS_TOKEN and CLOUDFLARE_ZONE_ID in dolphin-labs' `production-check` environment (main only,
#    dolphin-labs-ci-logs.tf). After each production deploy, cloudflare-stage.yml reads the zone's 5xx split by source
#    (.github/scripts/edge-status.cjs): the Worker's Cache API lookups are rows there and a miss is a 504, which on
#    2026-12-03 read as the site's own errors. Analytics Read on the two zones alone (production's and staging's), as
#    the site probe's token has for production (dolphin-site-probe.tf); it cannot read logs, deploy or change anything.
#    The value is in state, as with the other tokens Terraform mints. ROTATE with
#    `terraform apply -replace=cloudflare_account_token.dolphin_labs_ci_zone_analytics`.

locals {
  dolphin_labs_stage_zone_hostname = "gww-stage.dolphin-labs.dev"
  dolphin_front_stage_hostname     = "gww-front-stage.dolphin-labs.dev"
}

resource "cloudflare_zero_trust_access_application" "dolphin_labs_stage_zone" {
  account_id       = var.cloudflare_account_id
  name             = "Dolphin Labs staging (dolphin-labs.dev)"
  type             = "self_hosted"
  domain           = local.dolphin_labs_stage_zone_hostname
  session_duration = "24h"

  # As dolphin_labs_stage_check. Declared here, never left out: an application with no policy lets every request in.
  policies = [
    { id = cloudflare_zero_trust_access_policy.cc_games_allowed.id, precedence = 1 },
    { id = cloudflare_zero_trust_access_policy.cc_games_service.id, precedence = 2 },
    { id = cloudflare_zero_trust_access_policy.workers_stage_agents.id, precedence = 3 },
    { id = cloudflare_zero_trust_access_policy.dolphin_labs_stage_check.id, precedence = 4 },
  ]
}

resource "cloudflare_workers_custom_domain" "dolphin_labs_stage_zone" {
  account_id = var.cloudflare_account_id
  zone_id    = var.dolphin_zone_id
  hostname   = local.dolphin_labs_stage_zone_hostname
  service    = "dolphin-labs-stage"
  # Gated before it answers anything.
  depends_on = [cloudflare_zero_trust_access_application.dolphin_labs_stage_zone]
}

resource "cloudflare_zero_trust_access_application" "dolphin_front_stage" {
  account_id       = var.cloudflare_account_id
  name             = "Dolphin Labs staging, through dolphin-front"
  type             = "self_hosted"
  domain           = local.dolphin_front_stage_hostname
  session_duration = "24h"

  # As dolphin_labs_stage_zone: never without a policy.
  policies = [
    { id = cloudflare_zero_trust_access_policy.cc_games_allowed.id, precedence = 1 },
    { id = cloudflare_zero_trust_access_policy.cc_games_service.id, precedence = 2 },
    { id = cloudflare_zero_trust_access_policy.workers_stage_agents.id, precedence = 3 },
    { id = cloudflare_zero_trust_access_policy.dolphin_labs_stage_check.id, precedence = 4 },
  ]
}

# The Worker's own URLs, workers.dev and previews, held off: Access covers the hostname above and not those, and
# dolphin-front-stage has a service binding to dolphin-labs-stage that bypasses its Access gates.
import {
  to = cloudflare_workers_script_subdomain.dolphin_front_stage
  id = "${var.cloudflare_account_id}/dolphin-front-stage"
}

resource "cloudflare_workers_script_subdomain" "dolphin_front_stage" {
  account_id       = var.cloudflare_account_id
  script_name      = "dolphin-front-stage"
  enabled          = false
  previews_enabled = false
}

# dolphin-labs' cloudflare-stage.yml deploys the Worker ("Deploy dolphin-front-stage"). It must exist before this is
# created: Cloudflare refuses a domain for a Worker it does not have.
resource "cloudflare_workers_custom_domain" "dolphin_front_stage" {
  account_id = var.cloudflare_account_id
  zone_id    = var.dolphin_zone_id
  hostname   = local.dolphin_front_stage_hostname
  service    = "dolphin-front-stage"
  # Protected, and with no other address, before it answers anything.
  depends_on = [
    cloudflare_zero_trust_access_application.dolphin_front_stage,
    cloudflare_workers_script_subdomain.dolphin_front_stage,
  ]
}

resource "cloudflare_account_token" "dolphin_labs_ci_zone_analytics" {
  provider   = cloudflare.token_minter
  account_id = var.cloudflare_account_id
  name       = "dolphin-labs-ci-zone-analytics"
  policies = [{
    effect            = "allow"
    permission_groups = [{ id = local.cloudflare_observability_zone_groups.analytics_read }]
    resources = jsonencode({
      "com.cloudflare.api.account.zone.${var.gww_zone_id}"     = "*"
      "com.cloudflare.api.account.zone.${var.dolphin_zone_id}" = "*"
    })
  }]
}

resource "github_actions_environment_secret" "dolphin_labs_ci_zone_analytics" {
  provider        = github.dolphin_labs_ci
  repository      = local.dolphin_labs_ci_repository
  environment     = github_repository_environment.dolphin_labs_production_check.environment
  secret_name     = "CLOUDFLARE_ANALYTICS_TOKEN"
  plaintext_value = cloudflare_account_token.dolphin_labs_ci_zone_analytics.value
}

resource "github_actions_environment_variable" "dolphin_labs_ci_zone_id" {
  provider      = github.dolphin_labs_ci
  repository    = local.dolphin_labs_ci_repository
  environment   = github_repository_environment.dolphin_labs_production_check.environment
  variable_name = "CLOUDFLARE_ZONE_ID"
  value         = var.gww_zone_id
}

output "dolphin_labs_stage_zone" {
  description = "dolphin-labs-stage on a real zone, behind Access (dolphin-labs#3501)."
  value       = "https://${local.dolphin_labs_stage_zone_hostname}/"
}

output "dolphin_front_stage" {
  description = "dolphin-labs-stage through dolphin-front-stage, behind Access (dolphin-labs#13103)."
  value       = "https://${local.dolphin_front_stage_hostname}/"
}
