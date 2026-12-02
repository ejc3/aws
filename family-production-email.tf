variable "family_production_email_enabled" {
  type        = bool
  default     = false
  description = "Provision SES in the Family production account after its Family alerts topic is ready."
}

module "family_production_email" {
  source = "./modules/family-production-email"
  count  = var.family_production_email_enabled ? 1 : 0

  providers = {
    aws = aws.family_prod
  }

  zone_id       = local.family_email_sender.zone_id
  sender_domain = local.family_email_sender.domain
  dmarc_reports = local.dolphin_ej_address
}
