# family-prod-environments.tf -- the GitHub environments in dolphin-labs from which Family's production is released (dolphin-labs#8192).
#
# family-identity-prod, family-web-prod            deploy. Each will hold the token that may change its one Worker.
# family-identity-prod-look, family-web-prod-look  look at it from outside, and may run on a shared machine. They never get a deploy token.
#
# All let in `main` alone. They are made here before any workflow names them: GitHub makes an environment by itself as soon as one does, and that one lets every branch in. They come empty. Secrets and
# variables follow with the parts they belong to, and those need the owner's yes.
#
# family-prod, family-prod-smoke are the API's release and the check after it. Their being there starts nothing: that is said by the variable FAMILY_PROD_API_RELEASES (modules/family-api-release). dolphin-labs' release
# wants exactly one rule on each, the branch main, and goes red otherwise, or if one is taken away.
locals {
  family_prod_environments = toset(["family-identity-prod", "family-identity-prod-look", "family-prod", "family-prod-smoke", "family-web-prod", "family-web-prod-look"])
}

resource "github_repository_environment" "family_prod" {
  provider          = github.dolphin_labs_ci
  for_each          = local.family_prod_environments
  repository        = local.dolphin_labs_ci_repository
  environment       = each.value
  can_admins_bypass = true # as GitHub stores it for a private repository
  deployment_branch_policy {
    protected_branches     = false
    custom_branch_policies = true
  }
}

resource "github_repository_environment_deployment_policy" "family_prod_main" {
  provider       = github.dolphin_labs_ci
  for_each       = local.family_prod_environments
  repository     = local.dolphin_labs_ci_repository
  environment    = github_repository_environment.family_prod[each.value].environment
  branch_pattern = "main"
}
