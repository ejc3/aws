variable "name" {
  type        = string
  description = "The environment's prefix, as modules/family-key-copies has it."
  validation {
    condition     = can(regex("^family-(stage|prod)$", var.name))
    error_message = "name must be family-stage or family-prod."
  }
}

variable "account_id" {
  type        = string
  description = "The account that holds the copies: Family's staging account for staging, the backup account for production."
  validation {
    condition     = can(regex("^[0-9]{12}$", var.account_id))
    error_message = "account_id must be a 12-digit AWS account id."
  }
}

variable "region" {
  type        = string
  description = "The copies' Region."
  validation {
    condition     = can(regex("^[a-z]{2}-[a-z]+-[1-9]$", var.region))
    error_message = "region must be an AWS Region name."
  }
}

variable "admin_role_arn" {
  type        = string
  description = "The role this repository applies with in that account. It can look after the key and never use it, and with the rules on it can't change the key's policy either."
  validation {
    condition     = can(regex("^arn:aws:iam::${var.account_id}:role/[A-Za-z0-9+=,.@_-]+$", var.admin_role_arn))
    error_message = "admin_role_arn must be a role, without a path, in account_id."
  }
}

variable "copies" {
  type        = object({ bucket = string, log_group = string })
  description = "The bucket and the minute's log that a restore reads (modules/family-key-copies)."
}

variable "operator_role_arn" {
  type        = string
  description = "The management account's administration role, which only its administration machines have. From there alone can a person approve a restore, or ask for the key's end."
  validation {
    condition     = can(regex("^arn:aws:iam::[0-9]{12}:role/[A-Za-z0-9+=,.@_-]+$", var.operator_role_arn)) && !startswith(var.operator_role_arn, "arn:aws:iam::${var.account_id}:")
    error_message = "operator_role_arn must be one role, and of another account than the copies'."
  }
}

variable "rules_on" {
  type        = bool
  description = "Whether the two organization rules are on the account. Not before the hand-out was practised, and off after that only while a reviewed change of what they protect is applied: each way tells the owner (family-watch.tf)."
}

variable "practised" {
  type        = bool
  description = "Whether the hand-out was tried in AWS on made-up copies, each refusal included. The rules wait for it, and from then on the hourly look misses them when they are off."
}

variable "alarm_topic_arn" {
  type        = string
  description = "Where the alarms go: the family-alerts topic of this account and Region (modules/family-alerts). There is no key without one."
  validation {
    condition     = can(regex("^arn:aws:sns:${var.region}:${var.account_id}:[A-Za-z0-9_-]+$", var.alarm_topic_arn))
    error_message = "The recovery key needs an alarm topic in its own account and Region."
  }
}

variable "owner_mail" {
  type        = string
  sensitive   = true
  description = "The address that the restores' topic writes to (alert_email of modules/family-restore-tasks). The check compares it with who is really subscribed, by its SHA-256."
  validation {
    condition     = can(regex("^[^[:space:]@]+@[^[:space:]@]+[.][^[:space:]@]+$", var.owner_mail))
    error_message = "owner_mail must be one address."
  }
}

variable "restores" {
  type = object({
    cluster         = string
    vpc             = string
    subnets         = list(string)
    security_groups = list(string)
    topic           = string
    runner          = object({ family = string, role = string, containers = list(string) })
  })
  description = "Where a restore runs, by name (modules/family-restore-tasks): its cluster and network, the topic that tells the owner of each use, and the one task whose role may ask for a session."
  validation {
    condition = var.restores == null ? true : ( # null only while the key is off: the root refuses to switch it on then
      alltrue([for name in [var.restores.cluster, var.restores.topic, var.restores.runner.family, var.restores.runner.role] : can(regex("^${var.name}-restore[a-z-]*$", name))]) &&
      can(regex("^vpc-[0-9a-f]+$", var.restores.vpc)) && length(var.restores.subnets) > 0 && length(var.restores.security_groups) > 0 && length(var.restores.runner.containers) > 0
    )
    error_message = "restores must name this environment's own cluster, topic and task, with their network."
  }
}

variable "rehearsal" {
  type        = object({ bucket = string, log_group = string, lock_tables = list(string), wrapping_keys = list(string) })
  default     = null
  description = "A key service of its own on which a whole restore is tried: the bucket of its copies, the log of its minute's lines, its two lock tables, and its wrapping key in each Region. Null: there is none, and nobody may write a lock."
  validation {
    condition     = var.rehearsal == null ? true : var.rehearsal.bucket == "${var.name}-rehearsal-copies-${var.account_id}" && var.rehearsal.log_group == "/family/${var.name}-rehearsal-copies"
    error_message = "The rehearsal's own bucket and log: <name>-rehearsal-copies-<account> and /family/<name>-rehearsal-copies."
  }
  validation {
    # By its name: the lock tables of an environment that people use are never given here. A key's ARN has no name, so the role's policy goes by its alias (policies.tf).
    condition     = var.rehearsal == null ? true : length(var.rehearsal.lock_tables) == 2 && length(distinct(var.rehearsal.lock_tables)) == 2 && alltrue([for table in var.rehearsal.lock_tables : can(regex("^arn:aws:dynamodb:[a-z]{2}-[a-z]+-[0-9]:${var.account_id}:table/${var.name}-rehearsal-key-locks$", table))])
    error_message = "Two lock tables of this account, each named <name>-rehearsal-key-locks."
  }
  validation {
    condition     = var.rehearsal == null ? true : length(var.rehearsal.wrapping_keys) > 0 && length(var.rehearsal.wrapping_keys) <= 2 && alltrue([for key in var.rehearsal.wrapping_keys : can(regex("^arn:aws:kms:[a-z]{2}-[a-z]+-[0-9]:${var.account_id}:key/(mrk-)?[0-9a-f-]+$", key))])
    error_message = "The rehearsal's wrapping key, by its ARN in one or two Regions of this account."
  }
  validation {
    condition     = var.rehearsal == null || !endswith(var.name, "-prod")
    error_message = "A rehearsal never runs in production's account."
  }
}
