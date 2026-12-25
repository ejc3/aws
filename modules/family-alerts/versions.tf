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
    condition     = contains(["production", "backup", "staging", "outside watcher"], var.account_name)
    error_message = "account_name must be production, backup, staging or outside watcher."
  }
}
variable "region" { type = string }
variable "telegram_secret_arn" { type = string }

variable "email_endpoint" {
  type      = string
  sensitive = true
  validation {
    condition     = can(regex("^[^[:space:]@]+@[^[:space:]@]+[.][^[:space:]@]+$", var.email_endpoint))
    error_message = "The jumpbox must supply the approved email endpoint."
  }
}
