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

variable "operator" {
  type        = object({ role_arn = string, instance_arns = list(string) })
  description = "The management account's administration role, and the instances whose credentials count. From there alone can a person approve a restore, or ask for the key's end."
  validation {
    condition     = can(regex("^arn:aws:iam::[0-9]{12}:role/[A-Za-z0-9+=,.@_-]+$", var.operator.role_arn)) && !startswith(var.operator.role_arn, "arn:aws:iam::${var.account_id}:")
    error_message = "operator.role_arn must be one role, and of another account than the copies'."
  }
  validation {
    condition     = length(var.operator.instance_arns) > 0 && alltrue([for a in var.operator.instance_arns : can(regex("^arn:aws:ec2:[a-z0-9-]+:[0-9]{12}:instance/i-[0-9a-f]+$", a))])
    error_message = "operator.instance_arns must name at least one instance, without wildcards."
  }
}

variable "rules_on" {
  type        = bool
  default     = true
  description = "Whether the two organization rules are on the account. Off only for a reviewed change of what they protect, and on again in the next apply: each way tells the owner (family-watch.tf)."
}
