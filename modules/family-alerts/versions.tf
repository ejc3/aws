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
