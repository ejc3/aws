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

variable "owner_reviewer_id" {
  type = number
}

variable "stage_environment" {
  type = string
}
