# The names of Family's database instances, each said once. A restore from a backup makes a new instance under a name of
# its own, <name>-r<YYYYMMDD>-<HHMM> (dolphin-labs docs/family/PRODUCTION.md, section 3): set that name here and apply.
# A practice copy (family-scratch-<date>) never fits.

variable "family_prod_database" {
  type    = string
  default = "family-prod"
  validation {
    condition     = can(regex("^family-prod(-r[0-9]{8}-[0-9]{4})?$", var.family_prod_database))
    error_message = "family-prod, or family-prod-r<YYYYMMDD>-<HHMM>."
  }
}

variable "family_staging_database" {
  type    = string
  default = "family" # the instance dolphin-labs's staging stack makes
  validation {
    condition     = can(regex("^family(-r[0-9]{8}-[0-9]{4})?$", var.family_staging_database))
    error_message = "family, or family-r<YYYYMMDD>-<HHMM>."
  }
}
