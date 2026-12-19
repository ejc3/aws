# dolphin-labs-ci-logs.tf
#
# A read-only Workers Logs token for dolphin-labs-hq/dolphin-labs' GitHub Actions (dolphin-labs#583). After every
# production deploy, that repository's cloudflare-stage.yml runs its Playwright suite against gamesworthwatching.com and
# then reads the production Worker's (dolphin-labs-prod) Workers Logs for the same window: any exceededCpu,
# exceededMemory or exception outcome fails the run. On 2026-10-15 the Worker answered Error 1102 (exceededCpu, #435)
# while every check that existed stayed green. Until this secret exists the log step skips with a notice.
#
#   CLOUDFLARE_OBSERVABILITY_TOKEN   secret of the `production-check` environment in dolphin-labs-hq/dolphin-labs.
#                                    Workers Observability Read on this account and nothing else: it can query logs,
#                                    and cannot deploy, change, tail or read any zone. Cloudflare scopes this
#                                    permission to the account, not to one Worker, so it reads EVERY Worker's logs
#                                    (colton-games-prod's too), which is why only main may hold it. Checked
#                                    2026-10-16: a token with this one group answers the telemetry query (HTTP 200).
#
# An environment secret, admitted to the `main` branch only (as dolphin-relay.tf does for the relay's deploy token),
# rather than a repository secret: Workers Logs carry request paths and visitors' coarse location, and a repository
# secret is readable by every workflow run on any branch. The job that reads it (`e2e (Production)`) runs only on main.
#
# The token's value is in state, as with the other tokens Terraform mints (workers-deploy.tf); state is administration
# only, and no Secrets Manager copy is kept: nothing but that job needs it. ROTATE with
# `terraform apply -replace=cloudflare_account_token.dolphin_labs_ci_logs`; the next apply rewrites the GitHub secret.

locals {
  dolphin_labs_ci_repository  = "dolphin-labs"
  dolphin_labs_ci_environment = "production-check"
}

resource "cloudflare_account_token" "dolphin_labs_ci_logs" {
  provider   = cloudflare.token_minter
  account_id = var.cloudflare_account_id
  name       = "dolphin-labs-ci-logs"
  policies = [{
    effect            = "allow"
    permission_groups = [{ id = local.cloudflare_observability_account_groups.workers_observability_read }]
    resources         = jsonencode({ "com.cloudflare.api.account.${var.cloudflare_account_id}" = "*" })
  }]
}

# The administration agent's GitHub App on dolphin-labs-hq (environments, secrets and variables write), the same
# credentials dolphin-relay.tf reads ephemerally; its key never reaches state.
provider "github" {
  alias = "dolphin_labs_ci"
  owner = "dolphin-labs-hq"
  app_auth {
    id              = tostring(local.dolphin_relay_github_app.app_id)
    installation_id = tostring(local.dolphin_relay_github_app.installations["dolphin-labs-hq"])
    pem_file        = local.dolphin_relay_github_app.private_key
  }
}

resource "github_repository_environment" "dolphin_labs_production_check" {
  provider    = github.dolphin_labs_ci
  repository  = local.dolphin_labs_ci_repository
  environment = local.dolphin_labs_ci_environment
  # GitHub stores true for a private repository whatever is sent (dolphin-relay.tf); the branch policy is what holds.
  can_admins_bypass = true
  deployment_branch_policy {
    protected_branches     = false
    custom_branch_policies = true
  }
}

resource "github_repository_environment_deployment_policy" "dolphin_labs_production_check_main" {
  provider       = github.dolphin_labs_ci
  repository     = local.dolphin_labs_ci_repository
  environment    = github_repository_environment.dolphin_labs_production_check.environment
  branch_pattern = "main"
}

resource "github_actions_environment_secret" "dolphin_labs_ci_logs" {
  provider        = github.dolphin_labs_ci
  repository      = local.dolphin_labs_ci_repository
  environment     = github_repository_environment.dolphin_labs_production_check.environment
  secret_name     = "CLOUDFLARE_OBSERVABILITY_TOKEN"
  plaintext_value = cloudflare_account_token.dolphin_labs_ci_logs.value
}

# The Workers deploy token (workers-deploy.tf) for dolphin-labs' cloudflare-stage.yml deploy jobs, as a secret of a
# `cloudflare-deploy` environment admitted to `main` only. It was a repository secret, set by
# scripts/workers-deploy-secret.sh, and so readable by a workflow run on any branch. Workers Scripts Write reaches every
# Worker in the account, production included, and cannot be scoped to one (dolphin-relay.tf), so the branch rule is
# the control. Once the deploy jobs name the environment, the repository secret is deleted. Rotating workers_deploy
# (workers-deploy.tf) rewrites this secret on the next apply.
resource "github_repository_environment" "dolphin_labs_cloudflare_deploy" {
  provider          = github.dolphin_labs_ci
  repository        = local.dolphin_labs_ci_repository
  environment       = "cloudflare-deploy"
  can_admins_bypass = true
  deployment_branch_policy {
    protected_branches     = false
    custom_branch_policies = true
  }
}

resource "github_repository_environment_deployment_policy" "dolphin_labs_cloudflare_deploy_main" {
  provider       = github.dolphin_labs_ci
  repository     = local.dolphin_labs_ci_repository
  environment    = github_repository_environment.dolphin_labs_cloudflare_deploy.environment
  branch_pattern = "main"
}

resource "github_actions_environment_secret" "dolphin_labs_cloudflare_deploy" {
  provider        = github.dolphin_labs_ci
  repository      = local.dolphin_labs_ci_repository
  environment     = github_repository_environment.dolphin_labs_cloudflare_deploy.environment
  secret_name     = "CLOUDFLARE_API_TOKEN"
  plaintext_value = cloudflare_account_token.workers_deploy.value
}

# The R2 credential for dolphin-labs' share-preview font upload (dolphin-labs#3290, web/scripts/og-fonts.mjs): the Noto
# font chunks under og/fonts/ in dolphin-labs-media, which both share-preview Workers read. The Workers deploy token
# above holds Workers Scripts Write and Account Settings Read, not R2, so the upload step could not write the bucket.
# This is the bucket-scoped token dolphin-labs-media.tf already mints (Workers R2 Storage Bucket Item Read and Write on
# that one bucket only, never the account's other buckets), as secrets of the same main-only `cloudflare-deploy`
# environment. Cloudflare honours bucket-scoped item permissions only on R2's S3-compatible API, never on the REST API
# or `wrangler r2 object`, so the step gets the token's S3 pair, derived as dolphin-labs-media.tf does for the news
# function (key id = the token's id, secret = the SHA-256 of its value), and talks to
# https://<account id>.r2.cloudflarestorage.com. Named OG_FONTS_R2_* so the step that uses them takes them explicitly
# and no other step holds them.
resource "github_actions_environment_secret" "dolphin_labs_og_fonts_r2" {
  for_each = {
    OG_FONTS_R2_ACCESS_KEY_ID     = cloudflare_account_token.dolphin_labs_media_r2.id
    OG_FONTS_R2_SECRET_ACCESS_KEY = sha256(cloudflare_account_token.dolphin_labs_media_r2.value)
  }
  provider        = github.dolphin_labs_ci
  repository      = local.dolphin_labs_ci_repository
  environment     = github_repository_environment.dolphin_labs_cloudflare_deploy.environment
  secret_name     = each.key
  plaintext_value = each.value
}

# The same for dolphin-films (dolphin-labs-hq/dolphin-films, films-cloudflare-stage.yml): its staging deploy job takes the
# token from a main-only `cloudflare-deploy` environment, and its production job from the `cloudflare-production`
# environment it already uses (main only; it holds production's Turso pair and is not managed here), so the
# repository secret can be deleted. One environment per job, which is why production's copy goes into its own.
resource "github_repository_environment" "dolphin_films_cloudflare_deploy" {
  provider          = github.dolphin_labs_ci
  repository        = "dolphin-films"
  environment       = "cloudflare-deploy"
  can_admins_bypass = true
  deployment_branch_policy {
    protected_branches     = false
    custom_branch_policies = true
  }
}

resource "github_repository_environment_deployment_policy" "dolphin_films_cloudflare_deploy_main" {
  provider       = github.dolphin_labs_ci
  repository     = "dolphin-films"
  environment    = github_repository_environment.dolphin_films_cloudflare_deploy.environment
  branch_pattern = "main"
}

resource "github_actions_environment_secret" "dolphin_films_cloudflare_deploy" {
  provider        = github.dolphin_labs_ci
  repository      = "dolphin-films"
  environment     = github_repository_environment.dolphin_films_cloudflare_deploy.environment
  secret_name     = "CLOUDFLARE_API_TOKEN"
  plaintext_value = cloudflare_account_token.workers_deploy.value
}

resource "github_actions_environment_secret" "dolphin_films_cloudflare_production" {
  provider        = github.dolphin_labs_ci
  repository      = "dolphin-films"
  environment     = "cloudflare-production"
  secret_name     = "CLOUDFLARE_API_TOKEN"
  plaintext_value = cloudflare_account_token.workers_deploy.value
}

# Version pinning (dolphin-labs#5851, OpenNext's Cloudflare skew protection): before each production deploy,
# dolphin-labs' cloudflare-stage.yml lists dolphin-labs-prod's recent versions and the deployment mapping the live one
# carries (web/scripts/skew-pinning.mjs), as OpenNext documents with "an API token with Workers Scripts:Read". Workers
# Scripts Read on this account and nothing else: it lists and reads Worker scripts and versions, and cannot deploy or
# change anything. Cloudflare scopes it to the account, not one Worker, so it reads every Worker's code and bindings
# (never a secret's value): main only, in the same `cloudflare-deploy` environment as the deploy token. Until it exists
# the deploy pins nothing and says so ("Version pinning: off"), and builds and deploys as before. ROTATE with
# `terraform apply -replace=cloudflare_account_token.dolphin_labs_scripts_read`.
resource "cloudflare_account_token" "dolphin_labs_scripts_read" {
  provider   = cloudflare.token_minter
  account_id = var.cloudflare_account_id
  name       = "dolphin-labs-scripts-read"
  policies = [{
    effect            = "allow"
    permission_groups = [{ id = local.cloudflare_observability_account_groups.workers_scripts_read }]
    resources         = jsonencode({ "com.cloudflare.api.account.${var.cloudflare_account_id}" = "*" })
  }]
}

resource "github_actions_environment_secret" "dolphin_labs_scripts_read" {
  provider        = github.dolphin_labs_ci
  repository      = local.dolphin_labs_ci_repository
  environment     = github_repository_environment.dolphin_labs_cloudflare_deploy.environment
  secret_name     = "CF_WORKERS_SCRIPTS_API_TOKEN"
  plaintext_value = cloudflare_account_token.dolphin_labs_scripts_read.value
}
