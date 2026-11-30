# The Family release job uses its own GitHub environment, in dolphin-labs-hq/dolphin-labs, where
# Family's API deploy runs (.github/workflows/family-deploy-api.yml; docs/MONOREPO-MOVE.md there). The
# separate AWS trust policy also checks refs/heads/main when STS exchanges the job's OIDC token.
# ejc3/constellation's `family-stage` environment (and its role variable and main-only rule) was removed
# in phase 8: applying this destroys them.
# Through the dolphin-labs-hq installation (github.dolphin_labs_ci, dolphin-labs-ci-logs.tf). Limited to
# main, holding the role's ARN.
resource "github_repository_environment" "dolphin_labs_family_stage_api" {
  provider    = github.dolphin_labs_ci
  repository  = local.dolphin_labs_ci_repository
  environment = "family-stage"
  # GitHub stores true for a private repository whatever is sent (dolphin-relay.tf); the branch policy is what holds.
  can_admins_bypass = true
  deployment_branch_policy {
    protected_branches     = false
    custom_branch_policies = true
  }
}

resource "github_repository_environment_deployment_policy" "dolphin_labs_family_stage_api_main" {
  provider       = github.dolphin_labs_ci
  repository     = local.dolphin_labs_ci_repository
  environment    = github_repository_environment.dolphin_labs_family_stage_api.environment
  branch_pattern = "main"
}

resource "github_actions_environment_variable" "dolphin_labs_family_stage_api_role" {
  provider      = github.dolphin_labs_ci
  repository    = local.dolphin_labs_ci_repository
  environment   = github_repository_environment.dolphin_labs_family_stage_api.environment
  variable_name = "FAMILY_STAGE_DEPLOY_ROLE_ARN"
  value         = aws_iam_role.family_stage_api_ci.arn
}
