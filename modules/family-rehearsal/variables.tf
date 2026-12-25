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

variable "reader_role_arn" {
  type        = string
  default     = null
  description = "A role that may ask both lock tables whether a row is there and when it was wiped, never for the lock in it. Its own policy has to allow it too."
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

variable "copier_shut" {
  type        = list(object({ from = string, until = string }))
  default     = []
  description = "From when until when the directory can write neither a copy nor its minute's line, in UTC (2027-01-06T15:20:00Z), for half an hour at most each time: the moment of the loss in a try, to the second."
  validation {
    condition = alltrue([for shut in var.copier_shut : alltrue([for at in [shut.from, shut.until] : can(regex("^20[0-9]{2}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$", at))]) &&
    try(timecmp(shut.until, shut.from) > 0 && timecmp(shut.until, timeadd(shut.from, "30m")) <= 0, false)])
    error_message = "Two times in UTC, the second after the first and at most half an hour later."
  }
}

variable "list_writer" {
  type        = object({ role_arn = string, from = string, until = string })
  default     = null
  description = "The role of the task that writes Family's own list for a restore (family-list.json) among the records of the one that is tried, and from when until when it may, in UTC: three days at most."
  validation {
    condition = var.list_writer == null ? true : (var.list_writer.role_arn == "arn:aws:iam::${var.account_id}:role/${var.name}-restore-list" &&
      alltrue([for at in [var.list_writer.from, var.list_writer.until] : can(regex("^20[0-9]{2}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$", at))]) &&
    try(timecmp(var.list_writer.until, var.list_writer.from) > 0 && timecmp(var.list_writer.until, timeadd(var.list_writer.from, "72h")) <= 0, false))
    error_message = "The role <name>-restore-list of this account, and two times in UTC, the second at most three days after the first."
  }
  validation {
    condition     = var.list_writer == null || var.tried != null
    error_message = "There are records only while a restore is tried."
  }
}
