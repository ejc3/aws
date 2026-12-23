# family-stage-check.tf
#
# A Cloudflare Access service token for Family's staging web check in dolphin-labs-hq/dolphin-labs
# (.github/workflows/family-deploy-web.yml, docs/MONOREPO-MOVE.md phase 6). After that workflow deploys family-stage, the
# same job requests the Worker's workers.dev URL anonymously (it must go to the Access login) and with this token (`/` must
# be the build it just made, and the Worker must answer /api/health), and fails closed without it.
#
#   FAMILY_STAGE_ACCESS_CLIENT_ID, FAMILY_STAGE_ACCESS_CLIENT_SECRET
#     secrets of the `cloudflare-deploy` environment in dolphin-labs-hq/dolphin-labs (dolphin-labs-ci-logs.tf), which
#     admits `main` only: the deploy job holds that environment for its Workers token, and a job has one environment.
#     They are named apart from that environment's STAGE_ACCESS_* (dolphin-labs-stage-check.tf), which only
#     dolphin-labs-stage admits.
#
# As dolphin-labs-stage-check.tf: hostname-level Access takes precedence over the Worker-native gate, so the exact
# hostname gets the same three policies as the shared staging application plus the CI token. Preview URLs and the
# sibling staging Workers keep their Worker-level gate, which never admits this token.
# https://developers.cloudflare.com/workers/configuration/cloudflare-access/#understand-access-hierarchy
# The token lives in Terraform state and the main-only GitHub environment. Rotate between deploys with
# terraform apply -replace=cloudflare_zero_trust_access_service_token.family_stage_check

locals {
  family_stage_hostname = "family-stage.${cloudflare_workers_subdomain.cc_games.subdomain}.workers.dev"
  family_stage_smoke    = try(local.people.family_stage_smoke, null)
}

resource "cloudflare_zero_trust_access_service_token" "family_stage_check" {
  account_id = var.cloudflare_account_id
  name       = "dolphin-labs-family-stage-check"
  duration   = "8760h"
}

resource "cloudflare_zero_trust_access_policy" "family_stage_check" {
  account_id       = var.cloudflare_account_id
  name             = "Family staging check"
  decision         = "non_identity"
  session_duration = "24h"

  include = [{
    service_token = {
      token_id = cloudflare_zero_trust_access_service_token.family_stage_check.id
    }
  }]
}

resource "cloudflare_zero_trust_access_application" "family_stage_check" {
  account_id       = var.cloudflare_account_id
  name             = "Family staging"
  type             = "self_hosted"
  domain           = local.family_stage_hostname
  session_duration = "24h"

  policies = [
    { id = cloudflare_zero_trust_access_policy.cc_games_allowed.id, precedence = 1 },
    { id = cloudflare_zero_trust_access_policy.cc_games_service.id, precedence = 2 },
    { id = cloudflare_zero_trust_access_policy.workers_stage_agents.id, precedence = 3 },
    { id = cloudflare_zero_trust_access_policy.family_stage_check.id, precedence = 4 },
  ]
}

resource "github_actions_environment_secret" "family_stage_check_id" {
  provider        = github.dolphin_labs_ci
  repository      = local.dolphin_labs_ci_repository
  environment     = github_repository_environment.dolphin_labs_cloudflare_deploy.environment
  secret_name     = "FAMILY_STAGE_ACCESS_CLIENT_ID"
  plaintext_value = cloudflare_zero_trust_access_service_token.family_stage_check.client_id

  depends_on = [cloudflare_zero_trust_access_application.family_stage_check]
}

resource "github_actions_environment_secret" "family_stage_check_secret" {
  provider        = github.dolphin_labs_ci
  repository      = local.dolphin_labs_ci_repository
  environment     = github_repository_environment.dolphin_labs_cloudflare_deploy.environment
  secret_name     = "FAMILY_STAGE_ACCESS_CLIENT_SECRET"
  plaintext_value = cloudflare_zero_trust_access_service_token.family_stage_check.client_secret

  depends_on = [cloudflare_zero_trust_access_application.family_stage_check]
}

resource "github_actions_environment_variable" "family_stage_sync_url" {
  provider      = github.dolphin_labs_ci
  repository    = local.dolphin_labs_ci_repository
  environment   = github_repository_environment.dolphin_labs_cloudflare_deploy.environment
  variable_name = "FAMILY_STAGE_SYNC_URL"
  value         = local.family_stage_url
}

# The website's own address, for the health job and the API's release: they make one signed call through the site and see that the API takes it
# (dolphin-labs-hq/dolphin-labs#9043). Without it they make none and say so.
resource "github_actions_environment_variable" "family_stage_web_url" {
  provider      = github.dolphin_labs_ci
  repository    = local.dolphin_labs_ci_repository
  environment   = github_repository_environment.dolphin_labs_cloudflare_deploy.environment
  variable_name = "FAMILY_STAGE_WEB_URL"
  value         = "https://${local.family_stage_hostname}"
}

# The Access service token opens the staging site. The smoke then signs in to Family as the
# designated synthetic reviewer and checks its household before making any test writes.
resource "github_actions_environment_secret" "family_stage_smoke_email" {
  count       = local.family_stage_smoke == null ? 0 : 1
  provider    = github.dolphin_labs_ci
  repository  = local.dolphin_labs_ci_repository
  environment = github_repository_environment.dolphin_labs_cloudflare_deploy.environment
  secret_name = "FAMILY_STAGE_REVIEW_EMAIL"
  value       = try(local.family_stage_smoke.review_email, "")

  lifecycle {
    precondition {
      condition     = can(regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", local.family_stage_smoke.review_email))
      error_message = "people/addresses family_stage_smoke.review_email must be the existing staging Family review address."
    }
  }
}

resource "github_actions_environment_variable" "family_stage_smoke_household" {
  count         = local.family_stage_smoke == null ? 0 : 1
  provider      = github.dolphin_labs_ci
  repository    = local.dolphin_labs_ci_repository
  environment   = github_repository_environment.dolphin_labs_cloudflare_deploy.environment
  variable_name = "FAMILY_STAGE_SMOKE_HOUSEHOLD"
  value         = try(local.family_stage_smoke.household_id, "")

  lifecycle {
    precondition {
      condition = try(
        local.family_stage_smoke.household_id == tostring(local.family_stage_smoke.household_id) &&
        can(regex("^[A-Za-z0-9_-]+$", local.family_stage_smoke.household_id)),
        false,
      )
      error_message = "people/addresses family_stage_smoke.household_id must be the designated synthetic staging household ID as a string."
    }
  }
}
