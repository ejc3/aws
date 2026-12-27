variable "name" {
  type        = string
  description = "The environment's prefix: everything here is named <name>-key-copies."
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
  description = "The one Region of the bucket and the log. There is no second bucket and no replica."
  validation {
    condition     = can(regex("^[a-z]{2}-[a-z]+-[1-9]$", var.region))
    error_message = "region must be an AWS Region name."
  }
}

variable "admin_role_arn" {
  type        = string
  description = "The one role that may change the bucket's rules and the roles here: the role this repository applies with in that account. It can read, write and delete no copy itself, but it makes the roles that can, in review."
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
  default     = null
  description = "How the identity service signs in as the copier: its federation provider in account_id, and the audience and subject of the copier's tokens. The subject is the copier's own, never the key broker's. Null: the store, its rules and its watch stand, and nobody can write a copy yet. So a restore can be practised before the service is there."
  validation {
    condition     = var.federation == null ? true : startswith(var.federation.oidc_provider_arn, "arn:aws:iam::${var.account_id}:oidc-provider/")
    error_message = "oidc_provider_arn must be a federation provider in account_id."
  }
  validation {
    condition     = var.federation == null ? true : can(regex("^[A-Za-z0-9._:/-]{1,128}$", var.federation.audience))
    error_message = "audience must be an exact value: no wildcards, spaces or empty string."
  }
  validation {
    condition     = var.federation == null ? true : can(regex("^[A-Za-z0-9._/-]{1,120}:copier$", var.federation.subject))
    error_message = "subject must be the copier's own, <worker>:copier, without wildcards."
  }
}

variable "alarm_topic_arn" {
  type        = string
  description = "Where the alarms go: the family-alerts topic of this account and Region (modules/family-alerts). There are no copies without one."
  validation {
    condition     = can(regex("^arn:aws:sns:${var.region}:${var.account_id}:[A-Za-z0-9_-]+$", var.alarm_topic_arn))
    error_message = "The copies need an alarm topic in their own account and Region: nobody would be told of one that outlives its day."
  }
}

variable "armed" {
  type        = bool
  default     = false
  description = "Whether the alarms tell anybody. Off for the first apply: the service writes nothing yet, and S3's first inventory takes up to two days."
  validation {
    condition     = !var.armed || var.federation != null
    error_message = "Not armed before the service can write: the alarm that no daily copy comes would never end."
  }
}
