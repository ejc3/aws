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
  type = string
}

variable "staging_account_id" {
  type = string
}

variable "staging_oidc_arn" {
  type = string
}

variable "environment" {
  type        = string
  description = "The GitHub environment of production's release, by the attribute of its branch rule (family-prod-environments.tf), so that it is there and closed first."
  validation {
    condition     = var.environment == "family-prod"
    error_message = "The roles name family-prod, and so does dolphin-labs' release."
  }
}
