variable "family_production_email_enabled" {
  type        = bool
  default     = false
  description = "Provision SES in the Family production account after its Family alerts topic is ready."

  validation {
    condition     = !var.family_production_email_enabled || var.family_production_sender != null || var.aws_region == local.family_primary_region
    error_message = "Production SES must use staging's region to share its existing MAIL FROM MX record."
  }
}

# Which domain production's mails come from is the owner's choice, and it comes before the switch above: Amazon's
# approval, Apple's list of senders and what mail providers know of a sender all hang on it. Unset, it is the domain that
# staging sends from. The zone has to be one that this stack's Cloudflare token may write.
variable "family_production_sender" {
  type        = object({ domain = string, zone_id = string })
  default     = null
  description = "A domain of its own for Family production's mail, and its Cloudflare zone. Unset: staging's."

  validation {
    condition     = var.family_production_sender == null || can(regex("^[a-z0-9-]+(\\.[a-z0-9-]+)+$", var.family_production_sender.domain)) && can(regex("^[0-9a-f]{32}$", var.family_production_sender.zone_id))
    error_message = "It is a lowercase domain name and the id of its zone, 32 hex digits."
  }
  # Not staging's own, none below it, and none above it: production's DMARC record would then cover all of that domain.
  validation {
    condition = var.family_production_sender == null || !(
      endswith(".${try(var.family_production_sender.domain, "")}", ".${local.family_email_sender.domain}") ||
      endswith(".${local.family_email_sender.domain}", ".${try(var.family_production_sender.domain, "")}")
    )
    error_message = "Leave it unset to share staging's domain, whose return address has one owner of its records, staging. A domain above it is refused too."
  }
}

locals {
  family_production_sender = {
    domain          = try(var.family_production_sender.domain, local.family_email_sender.domain)
    zone_id         = try(var.family_production_sender.zone_id, local.family_email_sender.zone_id)
    from_local_part = local.family_email_sender.from_local_part
    # A domain of its own has nobody else's records for the return address yet, so production makes them.
    manage_mail_from_dns = var.family_production_sender != null
  }
}

# The zone is asked for its name, so that a domain and another one's zone never go together.
data "cloudflare_zone" "family_production_sender" {
  count   = var.family_production_email_enabled && var.family_production_sender != null ? 1 : 0
  zone_id = var.family_production_sender.zone_id

  lifecycle {
    postcondition {
      condition     = endswith(".${var.family_production_sender.domain}", ".${self.name}")
      error_message = "The zone of family_production_sender is not its domain's."
    }
  }
}

module "family_production_email" {
  source = "./modules/family-production-email"
  count  = var.family_production_email_enabled ? 1 : 0

  providers = {
    aws = aws.family_prod
  }

  account_id    = module.family_prod_account.account_id
  zone_id       = local.family_production_sender.zone_id
  sender_domain = local.family_production_sender.domain
  dmarc_reports = local.dolphin_ej_address
}
