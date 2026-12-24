variable "account_id" {
  type        = string
  description = "Family's production account."
  validation {
    condition     = can(regex("^[0-9]{12}$", var.account_id))
    error_message = "account_id must be a 12-digit AWS account id."
  }
}

variable "regions" {
  type        = object({ primary = string, replica = string })
  description = "Where the database runs, and where its copy is kept."
  validation {
    condition     = alltrue([for r in values(var.regions) : can(regex("^[a-z]{2}-[a-z]+-[1-9]$", r))]) && var.regions.primary != var.regions.replica
    error_message = "regions must be two different AWS Region names."
  }
}

variable "admin_role_name" {
  type        = string
  description = "The role this repository applies with there. It looks after the key, and starts and restores the copy in the second Region."
  validation {
    condition     = can(regex("^[A-Za-z0-9+=,.@_-]+$", var.admin_role_name))
    error_message = "admin_role_name must be one role's name, without a path or a wildcard."
  }
}

variable "stack_role_name" {
  type        = string
  description = "The role that applies the app's stack, and with it makes the database (dolphin-labs apps/family/infra/apps/family-prod)."
  validation {
    condition     = can(regex("^[A-Za-z0-9+=,.@_-]+$", var.stack_role_name)) && var.stack_role_name != var.admin_role_name
    error_message = "stack_role_name must be one role's name, and another than the administering role's."
  }
}
