# A6 owns production's family-alerts ingress. Consumers enable after W2 applies A6.
variable "family_prod_alerts_enabled" {
  type        = bool
  default     = false
  description = "Create the approved Family production alarm paths."
}

variable "family_prod_alert_email" {
  type        = string
  default     = null
  sensitive   = true
  description = "The owner's approved direct SNS email endpoint, supplied privately by the jumpbox."
}

variable "family_prod_alert_telegram_secret_arn" {
  type        = string
  default     = null
  description = "Exact production ARN for the owner-provisioned Telegram target secret."
}

module "family_prod_alerts" {
  count  = var.family_prod_alerts_enabled ? 1 : 0
  source = "./modules/family-alerts"
  providers = {
    aws = aws.family_prod
  }
  account_id          = module.family_prod_account.account_id
  account_name        = "production"
  region              = local.family_primary_region
  email_endpoint      = var.family_prod_alert_email
  telegram_secret_arn = var.family_prod_alert_telegram_secret_arn
}
