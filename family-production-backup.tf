locals {
  family_backup_storage_enabled      = false
  family_backup_dumps_expected       = false # the alarm for a night without a copy: on in the same step as dolphin-labs' schedule
  family_backup_ledger_enabled       = false
  family_erasure_ledger_name         = "family-backup-erasure"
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

# The backup account's own alerts, on the same channels as production's (family-production-alerts.tf). Dump storage cannot
# be switched on without them.
variable "family_backup_alerts_enabled" {
  type        = bool
  default     = false
  description = "Create the alarm paths of Family's backup account."
}

variable "family_backup_alert_telegram_secret_arn" {
  type        = string
  default     = null
  description = "Exact ARN, in the backup account, of the owner-provisioned Telegram target secret."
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
  email_endpoint      = var.family_prod_alert_email
  telegram_secret_arn = var.family_backup_alert_telegram_secret_arn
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
  alarm_topic_arn        = one(module.family_backup_alerts[*].ingress_topic_arn)
  ledger_name            = local.family_backup_ledger_enabled ? local.family_erasure_ledger_name : null
  dumps_expected         = local.family_backup_dumps_expected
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
