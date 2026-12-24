# A6 owns production's family-alerts ingress. Consumers enable after W2 applies A6.
variable "family_prod_alerts_enabled" {
  type        = bool
  default     = false
  description = "Create the approved Family production alarm paths."
}

module "family_prod_alerts_secret" {
  count           = var.family_prod_alerts_enabled ? 1 : 0
  source          = "./modules/family-alerts-secret"
  providers       = { aws = aws.family_prod }
  account_id      = module.family_prod_account.account_id
  admin_role_name = local.family_production_appliers.bootstrap_role_name
}

module "family_prod_alerts" {
  count  = var.family_prod_alerts_enabled ? 1 : 0
  source = "./modules/family-alerts"
  providers = {
    aws = aws.family_prod
  }
  account_id          = module.family_prod_account.account_id
  account_name        = "production"
  region              = local.family_primary_region
  email_endpoint      = local.browser_manager_owner # as the account's budget
  telegram_secret_arn = module.family_prod_alerts_secret[0].arn
}
