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
  validation {
    condition     = var.name != "family-prod" || var.replica_region != null
    error_message = "Production's key is multi-Region with a replica in the recovery Region (PRODUCTION.md B)."
  }
  validation {
    condition     = var.name != "family-stage" || var.replica_region == null
    error_message = "Staging's key is never replicated: only production has a recovery Region."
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
  description = "The identity instance's issuer for AWS federation, with its own signing key, used for nothing else: never the directory's person, app, device or model tokens (dolphin-labs docs/family/ENCRYPTION.md 5.3). Its tokens carry exactly this one aud, this sub and no azp claim. No default: the owner confirms the identity instance's hostname."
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
  description = "The directory's own issuers (person, app, device and model tokens) for this environment. Required: the federation issuer must be none of them."
  validation {
    condition     = length(var.person_token_issuers) > 0 && alltrue([for i in var.person_token_issuers : can(regex("^https://[^/\\s]+", i))])
    error_message = "Name the directory's own issuers (each an https:// URL), so the federation issuer can be checked against them."
  }
  validation {
    condition     = !contains([for i in var.person_token_issuers : lower(trimsuffix(i, "/"))], lower(var.federation.issuer_url))
    error_message = "The federation issuer must not be an issuer of person, app, device or model tokens."
  }
}

variable "alarm_topic_arn" {
  type        = string
  default     = null
  description = "The alert topic in the primary Region (PRODUCTION.md A6's family-alerts). Required with a replica: production alarms on both keys. Optional for staging, for O8's test of the primary rule."
  validation {
    condition     = var.alarm_topic_arn == null || can(regex("^arn:aws:sns:${var.primary_region}:${var.account_id}:[A-Za-z0-9_-]{1,256}$", var.alarm_topic_arn))
    error_message = "alarm_topic_arn must be an SNS topic in primary_region of account_id."
  }
  validation {
    condition     = var.replica_region == null || var.alarm_topic_arn != null
    error_message = "A key with a replica is production's: it needs alarm_topic_arn so both Regions alarm."
  }
}

variable "restore" {
  type        = object({ role_arn = string, vpc = string })
  default     = null
  description = "Once a whole restore may use the wrapping key from the account of the copies: the role that a session for it is made of (modules/family-recovery-key), and the network it runs in. It wraps and unwraps root keys with the primary, and reaches neither the replica nor the key that people are found by. Null: nobody but the broker."
  validation {
    condition     = var.restore == null ? true : can(regex("^arn:aws:iam::[0-9]{12}:role/${var.name}-key-copies-restore$", var.restore.role_arn)) && can(regex("^vpc-[0-9a-z]+$", var.restore.vpc))
    error_message = "The one role that this environment's recovery key names for a restore, and the restores' own network."
  }
}
