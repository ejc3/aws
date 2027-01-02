locals {
  family_backup_storage_enabled      = true
  family_backup_dumps_expected       = true # the alarm for a night without a copy: on in the same step as dolphin-labs' schedule
  family_backup_dumps_accepted_from  = null # "2027-01-31T12:00:00Z": only after family-backup-dump-hollow, once the smaller database was found to be right
  family_backup_ledger_enabled       = false
  family_erasure_ledger_name         = "family-backup-erasure"
  family_regional_rds_backup_enabled = true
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

# The backup account's own alerts, on the same channels as production's (family-production-alerts.tf). Dump storage cannot
# be switched on without them.
variable "family_backup_alerts_enabled" {
  type        = bool
  default     = true
  description = "Create the alarm paths of Family's backup account."
}

module "family_backup_alerts_secret" {
  count           = var.family_backup_alerts_enabled ? 1 : 0
  source          = "./modules/family-alerts-secret"
  providers       = { aws = aws.family_backup }
  account_id      = module.family_backup_account.account_id
  admin_role_name = local.family_production_appliers.bootstrap_role_name
}

module "family_backup_alerts" {
  count  = var.family_backup_alerts_enabled ? 1 : 0
  source = "./modules/family-alerts"
  providers = {
    aws = aws.family_backup
  }
  account_id          = module.family_backup_account.account_id
  account_name        = "backup"
  region              = local.family_primary_region
  email_endpoint      = local.browser_manager_owner
  telegram_secret_arn = module.family_backup_alerts_secret[0].arn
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
  database_identifier    = var.family_prod_database
  rds_storage_keys       = one(module.family_prod_database_key[*].keys)
  alarm_topic_arn        = one(module.family_backup_alerts[*].ingress_topic_arn)
  ledger_name            = local.family_backup_ledger_enabled ? local.family_erasure_ledger_name : null
  dumps_expected         = local.family_backup_dumps_expected
  dumps_accepted_from    = local.family_backup_dumps_accepted_from
  restorers = {
    role_arn      = local.family_production_appliers.pinned_role_arn
    instance_arns = concat([local.family_production_appliers.applier_instance_arn], local.family_production_appliers.break_glass_instance_arns)
  }
  depends_on = [aws_organizations_policy_attachment.family_backup_ledger]
}

output "family_backup" {
  value = one(module.family_backup[*].recovery)
}

# The OU's startup ceiling has the table name and region. Bind the provisioned account ID
# before creating the replica, since Organizations does not assign it until after OU bootstrap.
resource "aws_organizations_policy" "family_backup_ledger" {
  count = local.family_backup_storage_enabled && local.family_backup_ledger_enabled ? 1 : 0
  name  = "family-backup-erasure-ledger"
  type  = "SERVICE_CONTROL_POLICY"
  content = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid         = "DenyOtherReplicaAccounts"
      Effect      = "Deny"
      Action      = "dynamodb:CreateTableReplica"
      NotResource = "arn:aws:dynamodb:${local.family_recovery_region}:${module.family_backup_account.account_id}:table/${local.family_erasure_ledger_name}"
    }]
  })
}

resource "aws_organizations_policy_attachment" "family_backup_ledger" {
  count     = length(aws_organizations_policy.family_backup_ledger)
  policy_id = aws_organizations_policy.family_backup_ledger[0].id
  target_id = module.family_backup_account.account_id
}
