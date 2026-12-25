variable "name" {
  type = string
  validation {
    condition     = can(regex("^family-(stage|prod)$", var.name))
    error_message = "name must be family-stage or family-prod."
  }
}

variable "account_id" {
  type        = string
  description = "The account that runs the restores: Family's staging account for staging, the backup account for production."
  validation {
    condition     = can(regex("^[0-9]{12}$", var.account_id))
    error_message = "account_id must be a 12-digit AWS account id."
  }
}

variable "admin_role_arn" {
  type        = string
  description = "The role that aws.there applies as."
}

variable "roles" {
  type        = list(string)
  description = "The roles that the owner chooses after signing in, by name: approving, starting, and asking for the key's end. Nothing else is theirs."
  validation {
    condition     = length(var.roles) > 0 && alltrue([for role in var.roles : can(regex("^${var.name}-(recovery-(operator|key-end)|restore-person)$", role))])
    error_message = "Only the roles of this environment's restores that are for a person."
  }
}

variable "keys" {
  type        = map(list(string))
  description = "Each sign-in's hardware keys as they were registered: the SHA-256 of each key's ARN, which scripts/family-owner-sign-in-look.py prints. Empty until the owner has registered them."
  validation {
    condition     = contains(keys(var.keys), "everyday") && alltrue([for who in keys(var.keys) : contains(["everyday", "spare"], who)])
    error_message = "The everyday sign-in, and beside it only the spare one."
  }
  validation {
    condition     = alltrue([for key in flatten(values(var.keys)) : can(regex("^[0-9a-f]{64}$", key))]) && length(distinct(flatten(values(var.keys)))) == length(flatten(values(var.keys)))
    error_message = "Each key once, by the SHA-256 of its ARN."
  }
}

variable "rule_on" {
  type        = bool
  default     = false
  description = "Whether the organization's rule keeps everybody from changing these sign-ins. Not before the owner has set the passwords and registered the keys, since it refuses that too."
}

variable "guardrails" {
  type        = object({ target = string, name = string, content = string })
  description = "The basic limits on the account's unit (modules/app-account, output guardrails). From the moment the users are there they let in certified hardware keys alone."
  validation {
    condition     = alltrue([for sid in ["OnlyACertifiedHardwareKey", "NoCodeFromAnApp", "NorIsOneMade", "DenyAccessKeys"] : strcontains(var.guardrails.content, sid)])
    error_message = "The account's limits have to name these users first (person_users), and with that refuse every second factor but a certified security key."
  }
}

variable "attach" {
  type        = bool
  default     = false
  description = "True only in the change that puts the rule on, and false again in the next one. Without it a rule that isn't there stops the plan, whoever took it off."
}

variable "management_account_id" {
  type        = string
  description = "The management account, where the owner's administrator sign-in is."
  validation {
    condition     = can(regex("^[0-9]{12}$", var.management_account_id)) && var.management_account_id != var.account_id
    error_message = "management_account_id must be a 12-digit AWS account id, and not this account's."
  }
}

variable "how_many" {
  type        = map(number)
  description = "How many hardware keys each sign-in has, no more and no fewer. Two for the everyday one, one for the spare. One for the everyday one on staging, and while a stolen one is being replaced: then the rule can be back the same day."
  validation {
    condition     = toset(keys(var.how_many)) == toset(keys(var.keys)) && alltrue([for number in values(var.how_many) : contains([1, 2], number)])
    error_message = "One or two for each sign-in that there is."
  }
}

variable "uncertified" {
  type        = list(string)
  default     = []
  description = "Of the keys above, those that AWS knew no FIDO level for when they were registered, by the same SHA-256. The owner has them in the hand and their maker names the level; for any other key the check and the daily look say that it has none."
  validation {
    condition     = length(setsubtract(var.uncertified, flatten(values(var.keys)))) == 0
    error_message = "Only keys that are in keys."
  }
}

variable "any_level_until" {
  type        = string
  default     = null
  description = "Until when the account takes a key of any level (modules/app-account, person_keys_of_any_level_until). The last rule waits until this is empty."
}

variable "look_by" {
  type        = string
  description = "The management account's role of the daily look (family-owner-sign-in.tf), which alone may take this module's reading role."
}
