# family-identity-prod-environments.tf -- the two GitHub environments of production's key service in dolphin-labs (deploy-family-identity-prod.yml; dolphin-labs#8192).
#
# family-identity-prod       deploys the service. It will hold the token that may change that one Worker.
# family-identity-prod-look  looks at it from outside and reads whether a copy of the keys was opened. It never gets a deploy token, since it may run on a shared machine.
#
# Both let in `main` alone. They are made here before any workflow names them: GitHub makes an environment by itself as soon as one does, and that one lets every branch in. dolphin-labs' release stops before anything
# if one of them is missing.
#
# OFF. Their secrets and variables come later: those of the address with the route (once the owner has chosen the domain and the Cloudflare account), and the role that reads the statement with the recovery key.
locals {
  family_identity_prod_environments = false
  family_identity_prod_names        = { for kind, name in { deploy = "family-identity-prod", look = "family-identity-prod-look" } : kind => name if local.family_identity_prod_environments }
}

resource "github_repository_environment" "family_identity_prod" {
  provider          = github.dolphin_labs_ci
  for_each          = local.family_identity_prod_names
  repository        = local.dolphin_labs_ci_repository
  environment       = each.value
  can_admins_bypass = true # as GitHub stores it for a private repository
  deployment_branch_policy {
    protected_branches     = false
    custom_branch_policies = true
  }
}

resource "github_repository_environment_deployment_policy" "family_identity_prod_main" {
  provider       = github.dolphin_labs_ci
  for_each       = local.family_identity_prod_names
  repository     = local.dolphin_labs_ci_repository
  environment    = github_repository_environment.family_identity_prod[each.key].environment
  branch_pattern = "main"
}
