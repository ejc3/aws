variable "name" {
  type        = string
  description = "The environment's prefix inside its own account: the tables and the role are both <name>-key-locks."
  validation {
    condition     = can(regex("^(family-(stage|prod)|costume-stage)$", var.name))
    error_message = "name must be family-stage, family-prod or costume-stage."
  }
}

variable "account_id" {
  type        = string
  description = "The account that holds the tables and the role: the key broker's."
  validation {
    condition     = can(regex("^[0-9]{12}$", var.account_id))
    error_message = "account_id must be a 12-digit AWS account id."
  }
}

variable "regions" {
  type        = object({ first = string, second = string })
  description = "The two Regions. A lock is in both before its key is used, and a wipe is done only when both have it."
  validation {
    condition     = alltrue([for r in values(var.regions) : can(regex("^[a-z]{2}-[a-z]+-[1-9]$", r))]) && var.regions.first != var.regions.second
    error_message = "regions must be two different AWS Region names."
  }
}

variable "admin_role_arn" {
  type        = string
  description = "The one role that may change the role and the tables' policies: the role this repository applies with in that account. It can read and write no lock, nor let another account do it."
  validation {
    condition     = can(regex("^arn:aws:iam::${var.account_id}:role/[A-Za-z0-9+=,.@_-]+$", var.admin_role_arn))
    error_message = "admin_role_arn must be a role, without a path, in account_id."
  }
}

variable "federation" {
  type = object({
    oidc_provider_arn = string
    audience          = string
    subject           = string
  })
  description = "The key broker's federation provider, audience and subject (modules/family-key-broker): the service signs in to both roles as itself."
  validation {
    condition     = startswith(var.federation.oidc_provider_arn, "arn:aws:iam::${var.account_id}:oidc-provider/")
    error_message = "oidc_provider_arn must be a federation provider in account_id."
  }
  validation {
    condition     = alltrue([for v in [var.federation.audience, var.federation.subject] : can(regex("^[A-Za-z0-9._:/-]{1,128}$", v))])
    error_message = "audience and subject must be exact values: no wildcards, spaces or empty strings."
  }
}
