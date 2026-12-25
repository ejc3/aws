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

variable "people" {
  type        = list(string)
  default     = []
  description = "The owner's own sign-ins, by their ARNs (modules/family-owner-sign-in). Then they alone take the roles that approve a restore and ask for the key's end. Empty: a machine of the management account does, on staging, and in the test phase alone in production."
  validation {
    condition     = alltrue([for person in var.people : can(regex("^arn:aws:iam::${var.account_id}:user/${var.name}-owner(-spare)?$", person))])
    error_message = "Only the owner's sign-ins of this account, by the names of modules/family-owner-sign-in."
  }
  validation {
    condition     = var.name == "family-stage" || length(var.people) > 0 || var.test_phase.machine_approves
    error_message = "Outside staging only the owner's own sign-in approves: never a machine."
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
  type = object({
    bucket       = string
    log_group    = string
    lock_tables  = list(string)
    sealing_key  = string
    wrapping_key = string
    runner       = object({ family = string, role = string, containers = list(string) })
  })
  default     = null
  description = "A key service of its own on which a whole restore is tried (modules/family-rehearsal), and the one task that does. Null: there is none, and nobody may write a lock."
  validation {
    # By their names: nothing of an environment that people use is ever given here. A key's ARN has no name, so the role's policy goes by its alias (policies.tf).
    condition = var.rehearsal == null ? true : (
      var.rehearsal.bucket == "${var.name}-rehearsal-copies-${var.account_id}" && var.rehearsal.log_group == "/family/${var.name}-rehearsal-copies" &&
      length(var.rehearsal.lock_tables) == 2 && length(distinct(var.rehearsal.lock_tables)) == 2 &&
      alltrue([for table in var.rehearsal.lock_tables : can(regex("^arn:aws:dynamodb:[a-z]{2}-[a-z]+-[0-9]:${var.account_id}:table/${var.name}-rehearsal-key-locks$", table))]) &&
      var.rehearsal.runner.family == "${var.name}-restore-rehearsal" && var.rehearsal.runner.role == "${var.name}-restore-rehearsal"
    )
    error_message = "The bucket, the log, the two lock tables and the task of this environment's rehearsal, each by the name that says so."
  }
  validation {
    condition     = var.rehearsal == null ? true : alltrue([for key in [var.rehearsal.sealing_key, var.rehearsal.wrapping_key] : can(regex("^arn:aws:kms:${var.region}:${var.account_id}:key/(mrk-)?[0-9a-f-]+$", key))]) && var.rehearsal.sealing_key != var.rehearsal.wrapping_key
    error_message = "The rehearsal's two keys, by their ARNs in this account and Region."
  }
  validation {
    condition     = var.rehearsal == null || !endswith(var.name, "-prod")
    error_message = "A rehearsal never runs in production's account."
  }
}

variable "code_in_window" {
  type        = bool
  default     = false
  description = "Whether the person who approves (people) is shown the code in the window where they approved. True says: that window is on a device that no program of ours reaches. Otherwise the code goes by the message, which means by mail and to Telegram: then neither may be open on a machine that a program drives."
  validation {
    condition     = !var.code_in_window || length(var.people) > 0
    error_message = "Only a person is ever shown the code. A machine that approves isn't."
  }
}

variable "code_only_by_mail" {
  type        = bool
  default     = false
  description = "Without a device of the owner's own for a restore: the code goes only to owner_mail, which is then a mailbox opened on their own phone and nowhere else, and Telegram gets the message without it."
  validation {
    # by itself: the people aren't known yet when they come in the same plan, and nothing would be refused then
    condition     = !(var.code_only_by_mail && var.code_in_window)
    error_message = "One way at a time: the window on a device of the owner's own, or the mailbox on their phone."
  }
  validation {
    condition     = !(var.code_only_by_mail && var.test_phase.machine_sees_codes)
    error_message = "A code that the machine sees isn't kept to one mailbox."
  }
}

variable "test_phase" {
  type        = object({ machine_approves = bool, trial_waits_hours = number, machine_sees_codes = bool, also = list(string) })
  default     = { machine_approves = false, trial_waits_hours = 24, machine_sees_codes = false, also = [] }
  description = "What is looser than the design until anybody besides the owner's household uses this environment (family-test-phase.tf). The default is the design."
  validation {
    condition     = contains([0, 24], var.test_phase.trial_waits_hours)
    error_message = "A trial waits a day after its program was accepted, or in the test phase not at all."
  }
  validation {
    condition     = var.name == "family-stage" || !var.test_phase.machine_sees_codes
    error_message = "Outside staging a machine is never shown a code."
  }
}

variable "by_hand" {
  type        = object({ until = string, open = bool })
  default     = null
  description = "One copy opened without the hand-out: the restore's role can also be taken from an administration machine until this time (open), and from then on does nothing at all, for whoever holds it. Null: only the hand-out gives it."
  validation {
    condition     = var.by_hand == null || !var.rules_on
    error_message = "Not while the rules are on."
  }
}
