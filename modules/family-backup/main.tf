terraform {
  required_providers {
    aws = {
      source                = "hashicorp/aws"
      configuration_aliases = [aws.backup_recovery, aws.prod, aws.prod_recovery]
    }
  }
}

variable "production_account_id" {
  type = string
}

variable "backup_account_id" {
  type = string
}

variable "primary_region" {
  type = string
}

variable "recovery_region" {
  type = string
}

variable "bootstrap_role_name" {
  type = string
}

variable "enable_rds_replication" {
  type    = bool
  default = false
}

variable "rds_storage_keys" {
  type = object({
    primary_arn  = string
    recovery_arn = string
  })
  default = null
  validation {
    condition = var.rds_storage_keys == null ? !var.enable_rds_replication : (
      can(regex("^arn:aws:kms:${var.primary_region}:${var.production_account_id}:key/[a-zA-Z0-9-]+$", var.rds_storage_keys.primary_arn)) &&
      can(regex("^arn:aws:kms:${var.recovery_region}:${var.production_account_id}:key/[a-zA-Z0-9-]+$", var.rds_storage_keys.recovery_arn))
    )
    error_message = "Regional RDS replication requires approved storage key ARNs in the production account's primary and recovery regions."
  }
}

locals {
  production_root      = "arn:aws:iam::${var.production_account_id}:root"
  production_bootstrap = "arn:aws:iam::${var.production_account_id}:role/${var.bootstrap_role_name}"
  backup_root          = "arn:aws:iam::${var.backup_account_id}:root"
  backup_bootstrap     = "arn:aws:iam::${var.backup_account_id}:role/${var.bootstrap_role_name}"
}

output "recovery" {
  value = {
    rds_replicated_backup_arn = one(aws_db_instance_automated_backups_replication.production[*].arn)
  }
}
