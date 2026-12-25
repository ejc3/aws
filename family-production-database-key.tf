# The key that Family's production database is stored under, and its replica for the copy in the second Region
# (modules/family-database-key). README, "Family production database key", has the order.
#
# FIRST the key, then the database: RDS can't change the key of a database that is there. OFF until this is true, and never off
# again once the database exists: the keys refuse to be deleted.
variable "family_prod_database_key_enabled" {
  type        = bool
  default     = false
  description = "Create the key that Family's production database is stored under, and its replica in the recovery Region."
}

module "family_prod_database_key" {
  count  = var.family_prod_database_key_enabled ? 1 : 0
  source = "./modules/family-database-key"
  providers = {
    aws         = aws # the management account: the rule
    aws.primary = aws.family_prod
    aws.replica = aws.family_prod_recovery
  }
  account_id      = module.family_prod_account.account_id
  regions         = { primary = local.family_primary_region, replica = local.family_recovery_region }
  admin_role_name = local.family_production_appliers.bootstrap_role_name
  stack_role_name = basename(module.family_prod_account.terraform_role_arn)
}

output "family_prod_database_key" {
  description = "primary_arn is production.kms_key_arn of the app's production stack (dolphin-labs). No credentials."
  value       = one(module.family_prod_database_key[*].keys)
}
