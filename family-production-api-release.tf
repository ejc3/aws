# A2 depends on the production provider and account from A1. An environment name is
# not evidence of owner approval. Keep deployment authority disabled until W2 can
# verify that GitHub enforces the required reviewer for this private repository.
variable "family_prod_api_release_enabled" {
  type        = bool
  default     = false
  description = "Enable Family production release infrastructure after the owner and jumpbox verify required deployment review is available."
}

data "github_user" "family_prod_release_owner" {
  count    = var.family_prod_api_release_enabled ? 1 : 0
  provider = github.dolphin_labs_ci
  username = "ejc3"
}

module "family_prod_api_release" {
  count  = var.family_prod_api_release_enabled ? 1 : 0
  source = "./modules/family-api-release"
  providers = {
    aws       = aws.family_prod
    aws.stage = aws.family
    github    = github.dolphin_labs_ci
  }
  region             = local.family_primary_region
  account_id         = module.family_prod_account.account_id
  staging_account_id = module.family_account.account_id
  staging_oidc_arn   = aws_iam_openid_connect_provider.family_github.arn
  owner_reviewer_id  = tonumber(data.github_user.family_prod_release_owner[0].id)
  stage_environment  = github_repository_environment.dolphin_labs_family_stage_api.environment
}
