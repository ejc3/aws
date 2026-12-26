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
  default     = null
  description = "The GitHub environment of the workflow that brings the program here (modules/family-dump-image). Null while it is brought by hand (`program`)."
}

variable "program" {
  type = object({
    repository_arn = string
    repository_url = string
    digest         = string
  })
  default     = null
  description = "While no workflow brings it: the image that production's own copy is made with, by its digest, pulled from production's repository. dolphin-labs' stack lets this account do that (apps/family/infra/modules/app/dump.tf)."
  validation {
    condition     = (var.program == null) != (var.release_environment == null)
    error_message = "One of the two brings the program: `program`, or `release_environment` once family_prod_dump_image_enabled is on."
  }
  validation {
    # Without a digest it isn't refused here but where the image is put together, so that `terraform validate` passes while the restore is off and no digest is chosen yet.
    condition     = var.program == null ? true : var.program.digest == null || can(regex("^sha256:[0-9a-f]{64}$", var.program.digest))
    error_message = "program.digest is sha256: and 64 hex digits, never a tag: it is what publish-dump-image.sh printed."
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

variable "github_oidc_arn" {
  type        = string
  description = "GitHub's sign-in provider in this account. An account has one for each address, and the restores' image uses it as well (family-production-restores.tf)."
}

variable "github_oidc_arn" {
  type        = string
  description = "GitHub's sign-in provider in this account. An account has one for each address, and the restores' image uses it as well (family-production-restores.tf)."
}
