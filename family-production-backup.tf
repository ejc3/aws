locals {
  family_backup_storage_enabled      = false
  family_regional_rds_backup_enabled = false
}

provider "aws" {
  alias  = "family_prod_recovery"
  region = local.family_recovery_region
  assume_role {
    role_arn = "arn:aws:iam::${module.family_prod_account.account_id}:role/${local.family_production_appliers.bootstrap_role_name}"
  }
}

provider "aws" {
  alias  = "family_backup_recovery"
  region = local.family_recovery_region
  assume_role {
    role_arn = "arn:aws:iam::${module.family_backup_account.account_id}:role/${local.family_production_appliers.bootstrap_role_name}"
  }
}

variable "family_rds_recovery_storage_keys" {
  type = object({
    primary_arn  = string
    recovery_arn = string
  })
  default     = null
  description = "Operator-approved storage keys used by Family PostgreSQL and regional recovery."
}

module "family_backup" {
  count  = local.family_backup_storage_enabled ? 1 : 0
  source = "./modules/family-backup"
  providers = {
    aws                 = aws.family_backup
    aws.backup_recovery = aws.family_backup_recovery
    aws.prod            = aws.family_prod
    aws.prod_recovery   = aws.family_prod_recovery
  }
  production_account_id  = module.family_prod_account.account_id
  backup_account_id      = module.family_backup_account.account_id
  primary_region         = local.family_primary_region
  recovery_region        = local.family_recovery_region
  bootstrap_role_name    = local.family_production_appliers.bootstrap_role_name
  enable_rds_replication = local.family_regional_rds_backup_enabled
  rds_storage_keys       = var.family_rds_recovery_storage_keys
}

output "family_backup" {
  value = one(module.family_backup[*].recovery)
}
