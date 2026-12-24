terraform {
  required_providers {
    aws = {
      source = "hashicorp/aws"
    }
    archive = {
      source = "hashicorp/archive"
    }
  }
}

variable "account_id" { type = string }
variable "account_name" {
  type        = string
  description = "Which of Family's accounts this is, as each message says: they can have alarms of the same names."
  validation {
    condition     = contains(["production", "backup", "staging"], var.account_name)
    error_message = "account_name must be production, backup or staging."
  }
}
variable "region" { type = string }
variable "telegram_secret_arn" { type = string }

variable "restores_topic" {
  type        = string
  default     = null
  description = "The name of the topic with what is told of a restore (modules/family-restore-tasks), which goes to Telegram too. It has to be there first. The mail is that topic's own subscription."
  validation {
    condition     = var.restores_topic == null || can(regex("^family-(stage|prod|practice)-restore-uses$", var.restores_topic))
    error_message = "restores_topic must be the name of an environment's own topic."
  }
}

variable "email_endpoint" {
  type      = string
  sensitive = true
  validation {
    condition     = can(regex("^[^[:space:]@]+@[^[:space:]@]+[.][^[:space:]@]+$", var.email_endpoint))
    error_message = "The jumpbox must supply the approved email endpoint."
  }
}
