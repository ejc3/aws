# One app's own AWS account (constellation docs/APP-ACCOUNTS.md): what astryx-account.tf and
# astryx-stage.tf build for Astryx, as one module call. The app's repository applies inside the
# account with the role made here; nothing here builds what the app runs.

variable "app" {
  type        = string
  description = "The app's name: the account, its OU (ou_name), <app>-terraform, <app>-terraform-state-<id>, /infra/<app>."
  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,30}$", var.app))
    error_message = "app is lowercase letters, digits and hyphens."
  }
}
variable "ou_name" {
  type        = string
  description = "The OU's display name, e.g. Family."
}
variable "email" {
  type        = string
  description = "The account's root email: a people/addresses key (people.tf), never written in a file."
  sensitive   = true
}
variable "organization_root_id" {
  type = string
}
variable "region" {
  type = string
}
variable "global_actions" {
  type        = list(string)
  description = "Actions exempt from the region guardrail (the global services; dolphin-region-scp.tf's list)."
}
variable "appliers" {
  description = "The role of the designated apply instance. Only development accounts also admit the owner's container role."
  type = object({
    pinned_role_arn      = string
    applier_instance_arn = string
    # Further instances of the same role, for break-glass (a production account admits the recovery jumpbox).
    break_glass_instance_arns = optional(list(string), [])
    nextjs_dev_role_arn       = optional(string)
    restrict_bootstrap        = optional(bool, false)
    bootstrap_role_name       = optional(string, "OrganizationAccountAccessRole")
  })
  validation {
    condition     = !var.appliers.restrict_bootstrap || var.appliers.nextjs_dev_role_arn == null
    error_message = "A restricted bootstrap role admits only the pinned role, never a development container."
  }
  validation {
    condition     = alltrue([for arn in var.appliers.break_glass_instance_arns : can(regex("^arn:aws:ec2:[a-z0-9-]+:[0-9]{12}:instance/i-[0-9a-f]+$", arn))])
    error_message = "Break-glass appliers must be exact EC2 instance ARNs."
  }
}
variable "bootstrap_audit_key_arn" {
  type        = string
  default     = null
  description = "Reference the external organization audit key whose policy covers this account before importing a restricted bootstrap role."
}

variable "recovery" {
  type = object({
    region                 = string
    actions                = list(string)
    peer_vpc_arn           = string
    allow_buckets          = optional(bool, false)
    dynamodb_replica_table = optional(string)
    # More calls on that one table there, for a table that is not a replica of a ledger.
    dynamodb_table_actions = optional(list(string), [])
  })
  default     = null
  description = "Additional region with the listed recovery actions, a single authorized VPC peer and optional bucket creation."
  validation {
    condition     = var.recovery == null ? true : var.recovery.region != var.region && length(var.recovery.actions) > 0
    error_message = "Recovery must name a different region and at least one action."
  }
  validation {
    condition     = try(var.recovery.dynamodb_replica_table, null) == null || can(regex("^[a-z][a-z0-9-]{2,62}$", var.recovery.dynamodb_replica_table))
    error_message = "A recovery DynamoDB replica must name one table, without wildcards."
  }
}
variable "second_region_tables" {
  type = object({
    region = string
    names  = list(string)
  })
  default     = null
  description = "DynamoDB tables this account may have in one other Region, by name, for an account without a recovery Region. Nothing else is allowed there."
  validation {
    condition     = var.second_region_tables == null ? true : var.second_region_tables.region != var.region && length(var.second_region_tables.names) > 0 && alltrue([for n in var.second_region_tables.names : can(regex("^[a-z][a-z0-9-]{2,62}$", n))])
    error_message = "Name another Region and at least one table there, without wildcards."
  }
  validation {
    condition     = var.second_region_tables == null || var.recovery == null
    error_message = "An account with a recovery Region admits its tables there through recovery."
  }
}
variable "monthly_budget_usd" {
  type    = number
  default = null
}
variable "budget_email" {
  type      = string
  sensitive = true
  default   = null
  validation {
    condition     = var.monthly_budget_usd == null || var.budget_email != null
    error_message = "A configured monthly budget needs an alert recipient."
  }
}

# The app's staging host (optional): a remote-managed tunnel to its task, one hostname, and Access.
# On the host: login_path is behind Access (a native app's sign-in); api_path_regex goes to the API
# with no Access (the API checks its own tokens); with zero_port, the sync connection goes to zero-cache
# (sync_path_regex, stage.tf). Everything else is a 404: a path not named is never reachable.
variable "stage" {
  type = object({
    cloudflare_account_id = string
    zone_id               = string
    hostname              = string
    team_name             = string
    access_issuer         = string
    idp_ids               = list(string)
    api_port              = number
    zero_port             = optional(number)
    # An address of zero-cache's own, with a tunnel and a connector of its own (stage-sync.tf).
    sync_hostname  = optional(string)
    login_path     = string
    api_path_regex = string
    # Who may sign in at login_path: existing Access policies (e.g. the family allowlist).
    login_policy_ids = list(string)
    # Audience of a separate staging site, for the app to verify at its own token exchange.
    site_access_aud = optional(string)
  })
  default = null
  validation {
    # The connector's Access-required rule is this path as a regex: plain path characters only, so
    # no metacharacter can make it miss while the API's bypass rule still matches.
    condition     = var.stage == null || can(regex("^/[A-Za-z0-9/_-]+$", var.stage.login_path))
    error_message = "stage.login_path is a plain path: /, letters, digits, _ and -."
  }
  validation {
    condition     = try(var.stage.sync_hostname, null) == null ? true : var.stage.zero_port != null && var.stage.sync_hostname != var.stage.hostname
    error_message = "stage.sync_hostname is an address of its own, for an app that has a zero_port."
  }
}

# The app's sending domain (optional, email.tf): an SES identity in the app's account for `domain` (a
# subdomain of the zone, with no mail of its own), DKIM and MAIL FROM records in the zone, and the
# address the app sends from, `from_local_part`@`domain`, in the pointer. An identity sharing existing MAIL FROM DNS
# can leave those records with their current owner.
variable "email_sender" {
  type = object({
    zone_id              = string
    domain               = string
    from_local_part      = string
    manage_mail_from_dns = optional(bool, true)
    configuration_set = optional(object({
      name = string
      arn  = string
    }))
    email_forwarding_enabled = optional(bool)
  })
  default = null
  validation {
    condition     = var.email_sender == null || can(regex("^[a-z0-9-]+(\\.[a-z0-9-]+)+$", var.email_sender.domain))
    error_message = "email_sender.domain is a lowercase domain name."
  }
  validation {
    condition     = var.email_sender == null || can(regex("^[a-z0-9][a-z0-9.+-]{0,63}$", var.email_sender.from_local_part))
    error_message = "email_sender.from_local_part is a plain local part (lowercase letters, digits, . + -)."
  }
}

variable "person_users" {
  type        = list(string)
  default     = []
  description = "IAM users that may exist here after all, by name: a person's own sign-in with hardware keys (modules/family-owner-sign-in). Never with an access key."
  validation {
    condition     = alltrue([for name in var.person_users : can(regex("^[a-z][a-z0-9-]{2,63}$", name))])
    error_message = "Full names, without a path or a wildcard."
  }
}

variable "person_keys_of_any_level_until" {
  type        = string
  default     = null
  description = "Only to register a hardware key that AWS knows no FIDO level for yet (a quite new model or firmware): until when a key of any level is taken, in UTC (2027-01-08T20:00:00Z), 24 hours ahead at most. Until then a passkey that a browser keeps would be taken as well. A code from an app never is."
  validation {
    condition = var.person_keys_of_any_level_until == null ? true : can(regex("^20[0-9]{2}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$", var.person_keys_of_any_level_until)) && try(
    timecmp(var.person_keys_of_any_level_until, timeadd(plantimestamp(), "24h")) <= 0, false)
    error_message = "A time in UTC, at most 24 hours from now."
  }
}
