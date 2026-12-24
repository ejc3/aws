terraform {
  required_providers {
    aws = {
      source                = "hashicorp/aws"
      configuration_aliases = [aws.stage]
    }
    github = {
      source = "integrations/github"
    }
    archive = {
      source = "hashicorp/archive"
    }
  }
}

variable "region" {
  type = string
}

variable "account_id" {
  type        = string
  description = "Production's account."
}

variable "staging_account_id" {
  type = string
}

variable "release" {
  type = object({
    oidc_provider_arn = string # GitHub's, in production's account
    proof_table_arn   = string
    proof_table       = string
  })
  description = "What modules/family-api-release made and the copy's image shares with the API's."
  validation {
    condition     = var.release != null
    error_message = "Turn on family_prod_api_release_enabled first (runbook, step 5)."
  }
}

variable "staging_oidc_arn" {
  type        = string
  description = "GitHub's identity provider in the staging account."
}

variable "writer_role_arn" {
  type        = string
  description = "The role that the copy's task has (modules/family-backup)."
  validation {
    condition     = var.writer_role_arn != null
    error_message = "Turn on family_backup_storage_enabled first (runbook, step 6)."
  }
}

variable "alarm_topic_arn" {
  type        = string
  description = "Where the alarm goes: production's topic (modules/family-alerts)."
  validation {
    condition     = var.alarm_topic_arn != null
    error_message = "Turn on family_prod_alerts_enabled first (runbook, step 1)."
  }
}
