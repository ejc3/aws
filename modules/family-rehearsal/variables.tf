variable "name" {
  type        = string
  description = "The environment beside which the rehearsal stands. Every name here begins with <name>-rehearsal."
  validation {
    condition     = can(regex("^[a-z][a-z-]*-stage$", var.name))
    error_message = "A rehearsal stands beside a staging environment, never in production's account."
  }
}

variable "account_id" {
  type = string
}

variable "regions" {
  type        = object({ first = string, second = string })
  description = "The lock tables are in both. Everything else is in the first."
  validation {
    condition     = var.regions.first != var.regions.second
    error_message = "The service refuses lock tables in one Region only."
  }
}

variable "admin_role_arn" {
  type        = string
  description = "The role that both providers apply as. Nobody else administers anything here."
}

variable "federation" {
  type        = object({ issuer_url = string, audience = string, subjects = object({ broker = string, copier = string }) })
  description = "The rehearsal directory's own issuer, and the two subjects that it signs for."
  validation {
    condition     = can(regex("^https://[a-z0-9-]+-rehearsal\\.[a-z0-9.-]+/[a-z-]+$", var.federation.issuer_url)) && alltrue([for s in values(var.federation.subjects) : can(regex("-rehearsal:", s))]) && var.federation.subjects.broker != var.federation.subjects.copier
    error_message = "The issuer and both subjects have to say that they are a rehearsal's, and the subjects differ."
  }
}

variable "sign_in" {
  type        = bool
  default     = true
  description = "Whether the directory can sign in: its provider and its three roles. False first when the rehearsal ends, before its address goes."
}

variable "tried" {
  type        = object({ restorer_role = string, task_role = string })
  default     = null
  description = "By name, the role whose sessions restore here, and the role of the task that does. Null: the directory is only being filled, nobody opens a copy, and there is no place for a restore's records."
  validation {
    condition     = var.tried == null ? true : var.tried.restorer_role == "${var.name}-recovery-practice" && var.tried.task_role == "${var.name}-restore-rehearsal"
    error_message = "Only the role that opens made-up things, and the rehearsal's own task."
  }
}
