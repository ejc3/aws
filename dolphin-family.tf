# dolphin-family.tf
#
# Dolphin Family (dolphin-labs-hq/dolphin-family): the protected GitHub environment `cloudflare-deploy`, whose deployment
# policy admits `main` alone, with the Cloudflare account's id. It holds no deploy token, so nothing deploys to
# Cloudflare from that repository. Its runners are in runner-app.tf.

locals {
  dolphin_family_repository  = "dolphin-family"
  dolphin_family_environment = "cloudflare-deploy"
}

# Only a job running on `main` may enter this environment. The administration
# app's provider on dolphin-labs-hq (dolphin-labs-ci-logs.tf), which has environments, secrets and variables write.
resource "github_repository_environment" "dolphin_family" {
  provider    = github.dolphin_labs_ci
  repository  = local.dolphin_family_repository
  environment = local.dolphin_family_environment
  # GitHub stores true for a private repository whatever is sent; the main-only branch policy is what holds (the
  # probe recorded in dolphin-relay.tf, 2026-10-12).
  can_admins_bypass = true
  deployment_branch_policy {
    protected_branches     = false
    custom_branch_policies = true
  }
}

resource "github_repository_environment_deployment_policy" "dolphin_family_main" {
  provider       = github.dolphin_labs_ci
  repository     = local.dolphin_family_repository
  environment    = github_repository_environment.dolphin_family.environment
  branch_pattern = "main"
}

resource "github_actions_environment_variable" "dolphin_family_account" {
  provider      = github.dolphin_labs_ci
  repository    = local.dolphin_family_repository
  environment   = github_repository_environment.dolphin_family.environment
  variable_name = "CLOUDFLARE_ACCOUNT_ID"
  value         = var.cloudflare_account_id
}

output "dolphin_family" {
  description = "dolphin-family's deploy environment."
  value = {
    github_environment = "dolphin-labs-hq/${local.dolphin_family_repository}:${local.dolphin_family_environment}"
  }
}
