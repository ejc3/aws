variable "database_identifier" {
  type        = string
  default     = "family-prod"
  description = "The production database instance's name: family-prod, or after a restore family-prod-r<YYYYMMDD>-<HHMM>."
  validation {
    condition     = can(regex("^family-prod(-r[0-9]{8}-[0-9]{4})?$", var.database_identifier))
    error_message = "family-prod, or family-prod-r<YYYYMMDD>-<HHMM>."
  }
}

data "aws_db_instance" "production" {
  count                  = var.enable_rds_replication ? 1 : 0
  provider               = aws.prod
  db_instance_identifier = var.database_identifier
}

resource "aws_db_instance_automated_backups_replication" "production" {
  count                  = var.enable_rds_replication ? 1 : 0
  provider               = aws.prod_recovery
  source_db_instance_arn = data.aws_db_instance.production[0].db_instance_arn
  kms_key_id             = try(var.rds_storage_keys.recovery_arn, null)
  retention_period       = 7

  lifecycle {
    prevent_destroy = true
    precondition {
      condition = (
        data.aws_db_instance.production[0].engine == "postgres" &&
        data.aws_db_instance.production[0].multi_az &&
        data.aws_db_instance.production[0].storage_encrypted &&
        data.aws_db_instance.production[0].kms_key_id == try(var.rds_storage_keys.primary_arn, null) &&
        data.aws_db_instance.production[0].backup_retention_period == 7
      )
      error_message = "Regional recovery requires the encrypted Family Multi-AZ PostgreSQL instance and its seven-day automated backup window."
    }
  }
}
