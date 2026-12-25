# A2 uses A1's production account. W2 enables these resources after reviewing
# the infrastructure plan. Individual releases run through CI/CD.
variable "family_prod_api_release_enabled" {
  type        = bool
  default     = false
  description = "Provision the Family CI/CD release controls for W2 verification."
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
  environment        = github_repository_environment_deployment_policy.family_prod_main["family-prod"].environment
  account_id         = module.family_prod_account.account_id
  staging_account_id = module.family_account.account_id
  staging_oidc_arn   = aws_iam_openid_connect_provider.family_github.arn
  alarm_topic_arn    = one(module.family_prod_alerts[*].ingress_topic_arn)
}
