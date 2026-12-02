variable "name" {
  type        = string
  description = "The environment's prefix inside its own account: the role is <name>-key-broker and the key alias alias/<name>-key-broker."
  validation {
    condition     = can(regex("^family-(stage|prod)$", var.name))
    error_message = "name must be family-stage or family-prod."
  }
}

variable "account_id" {
  type        = string
  description = "The account that holds the key, the role and the federation provider. Both providers must be in it."
  validation {
    condition     = can(regex("^[0-9]{12}$", var.account_id))
    error_message = "account_id must be a 12-digit AWS account id."
  }
}

variable "primary_region" {
  type = string
  validation {
    condition     = can(regex("^[a-z]{2}-[a-z]+-[1-9]$", var.primary_region))
    error_message = "primary_region must be an AWS Region name."
  }
}

variable "replica_region" {
  type        = string
  default     = null
  description = "The recovery Region of the key's replica. null: a primary key alone (staging)."
  validation {
    condition     = var.replica_region == null || (can(regex("^[a-z]{2}-[a-z]+-[1-9]$", var.replica_region)) && var.replica_region != var.primary_region)
    error_message = "replica_region must be another AWS Region than primary_region."
  }
}

variable "key_admin_role_arn" {
  type        = string
  description = "The one role that administers the keys: the role this repository applies with in that account. It manages them and their policies; it cannot use them, delete them or disable them."
  validation {
    condition     = can(regex("^arn:aws:iam::${var.account_id}:role/[A-Za-z0-9+=,.@_-]+$", var.key_admin_role_arn))
    error_message = "key_admin_role_arn must be a role, without a path, in account_id."
  }
}

variable "federation" {
  type = object({
    issuer_url = string
    audience   = string
    subject    = string
  })
  description = "The identity instance's issuer for AWS federation, with its own signing key, used for nothing else: never the directory's person, app, device or model tokens (dolphin-labs docs/family/ENCRYPTION.md 5.3). No default: the owner confirms the identity instance's hostname."
  validation {
    condition     = can(regex("^https://[a-z0-9]([a-z0-9-]*[a-z0-9])?(\\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+(/[A-Za-z0-9._~-]+)*$", var.federation.issuer_url)) && length(var.federation.issuer_url) <= 255
    error_message = "issuer_url must be https://host[/path], lower-case host, no port, query, fragment or trailing slash."
  }
  validation {
    condition     = alltrue([for v in [var.federation.audience, var.federation.subject] : can(regex("^[A-Za-z0-9._:/-]{1,128}$", v))])
    error_message = "audience and subject must be exact values: no wildcards, spaces or empty strings."
  }
}

variable "person_token_issuers" {
  type        = list(string)
  default     = []
  description = "The directory's own issuers (person, app, device and model tokens). The federation issuer must be none of them."
  validation {
    condition     = !contains([for i in var.person_token_issuers : lower(trimsuffix(i, "/"))], lower(var.federation.issuer_url))
    error_message = "The federation issuer must not be an issuer of person, app, device or model tokens."
  }
}

variable "encryption_context" {
  type = object({
    key            = string
    value_patterns = list(string)
  })
  # services/identity/src/keywrap.ts kmsWrapper binds each root key to {"dolphin-identity": context}, and
  # keychain.ts wraps only root keys through it, with rootContext: "root/<id>/<scope type>/<scope id>".
  default = {
    key            = "dolphin-identity"
    value_patterns = ["root/*"]
  }
  description = "The one encryption context key the broker must send, and the patterns its value may take."
  validation {
    condition = (
      can(regex("^[A-Za-z0-9_-]{1,64}$", var.encryption_context.key)) &&
      length(var.encryption_context.value_patterns) > 0 &&
      alltrue([for p in var.encryption_context.value_patterns : can(regex("^[A-Za-z0-9_-]+/", p))])
    )
    error_message = "encryption_context needs one plain key and value patterns that each begin with a fixed prefix and a slash."
  }
}

variable "alarm_topic_arn" {
  type        = string
  default     = null
  description = "The alert topic in the primary Region (PRODUCTION.md A6's family-alerts). Required with a replica: production alarms on both keys."
  validation {
    condition     = var.alarm_topic_arn == null || can(regex("^arn:aws:sns:${var.primary_region}:${var.account_id}:[A-Za-z0-9_-]{1,256}$", var.alarm_topic_arn))
    error_message = "alarm_topic_arn must be an SNS topic in primary_region of account_id."
  }
  validation {
    condition     = var.replica_region == null || var.alarm_topic_arn != null
    error_message = "A key with a replica is production's: it needs alarm_topic_arn so both Regions alarm."
  }
}
