terraform {
  required_providers {
    aws = {
      source = "hashicorp/aws"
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
  description = "The backup account."
}

variable "copies" {
  type = object({
    primary_bucket  = string
    primary_key_arn = string
  })
  description = "Where the nightly copies are (modules/family-backup)."
  validation {
    condition     = var.copies != null
    error_message = "Turn on family_backup_storage_enabled first (runbook, step 6)."
  }
}

variable "alarm_topic_arn" {
  type        = string
  description = "Where the alarm goes: the topic of the copies' other alarms."
}

variable "release_environment" {
  type        = string
  description = "The GitHub environment of the workflow that brings the program here (modules/family-dump-image)."
  validation {
    condition     = var.release_environment != null
    error_message = "Turn on family_prod_dump_image_enabled first: the program comes from there."
  }
}

variable "disk_gib" {
  type        = number
  description = "Room for the copy and the restored database: twice the production database's cap."
  validation {
    condition     = var.disk_gib == floor(var.disk_gib) && var.disk_gib >= 21 && var.disk_gib <= 200
    error_message = "Fargate gives a task from 21 to 200 GiB, in whole ones."
  }
}

variable "empty_until" {
  type        = string
  default     = null
  description = "Until this day (YYYY-MM-DD) a copy without any household may pass: before the first household there is nothing in it. The program ignores a day more than 90 days ahead."
  validation {
    condition     = var.empty_until == null ? true : can(regex("^20[0-9]{2}-[0-9]{2}-[0-9]{2}$", var.empty_until)) && can(timeadd("${var.empty_until}T00:00:00Z", "0h"))
    error_message = "A day, as YYYY-MM-DD, or null."
  }
}

variable "github_oidc_arn" {
  type        = string
  description = "GitHub's sign-in provider in this account. An account has one for each address, and the restores' image uses it as well (family-production-restores.tf)."
}
