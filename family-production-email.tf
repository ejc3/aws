variable "family_production_email_enabled" {
  type        = bool
  default     = false
  description = "Provision SES in the Family production account after its Family alerts topic is ready."

  validation {
    condition     = !var.family_production_email_enabled || var.aws_region == local.family_primary_region
    error_message = "Production SES must use staging's region to share its existing MAIL FROM MX record."
  }
}

module "family_production_email" {
  source = "./modules/family-production-email"
  count  = var.family_production_email_enabled ? 1 : 0

  providers = {
    aws = aws.family_prod
  }

  account_id    = module.family_prod_account.account_id
  zone_id       = local.family_email_sender.zone_id
  sender_domain = local.family_email_sender.domain
  dmarc_reports = local.dolphin_ej_address
}
