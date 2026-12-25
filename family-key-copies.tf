# The copies of the keys Family's identity service holds, outside Cloudflare (dolphin-labs docs/family/KEY-COPIES.md, step 4),
# from modules/family-key-copies: the bucket with its lock, the log with a line a minute, the role that writes them, the
# purge that ends each copy on time, the watcher that looks whether it does, and their alarms.
#
# STAGING'S copies are in Family's staging account, beside its key broker and lock tables (decided 2026-12-23): there is no
# separate account for them, so staging can't show that a restore works with the main account gone. Production's go in the
# backup account, as a second call with its names, once production's identity service has an issuer. That account then needs
# a federation provider of its own; staging uses the key broker's, since an account has one provider for an issuer.
#
# ON for staging by family_key_copies_stage_enabled, and never off again: a locked copy stays its 10 days, and the bucket, the
# log and the guard refuse deletion.

variable "family_key_copies_stage_enabled" {
  type        = bool
  default     = true # the owner's yes: dolphin-labs-hq/dolphin-labs#9836, question 13. About $6.50 a month for all of staging's key copies
  description = "Create the bucket, log and role for the copies of Family staging's keys."
}

variable "family_key_copies_stage_armed" {
  type        = bool
  default     = false
  description = "Let the alarms on the copies of Family staging's keys tell the owner. On once the service writes and S3's first inventory is there."
}

module "family_key_copies_stage" {
  # With the broker, whose federation provider it trusts.
  for_each = { for k, v in module.family_key_broker_stage : k => v if var.family_key_copies_stage_enabled }
  source   = "./modules/family-key-copies"
  providers = {
    aws        = aws # the management account: the guard
    aws.copies = aws.family
  }
  name           = "family-stage"
  account_id     = module.family_account.account_id
  region         = var.aws_region
  admin_role_arn = "arn:aws:iam::${module.family_account.account_id}:role/OrganizationAccountAccessRole"
  federation = {
    oidc_provider_arn = each.value.broker.oidc_provider_arn
    audience          = each.value.broker.audience
    # dolphin-labs services/identity signs the copier's tokens with this subject, and the broker's with another.
    subject = "family-identity-stage:copier"
  }
  # The staging account's own way to the owner. While that is off this is null, and the module refuses the plan: an alarm that
  # names no topic tells nobody.
  alarm_topic_arn = one(module.family_staging_alerts[*].ingress_topic_arn)
  armed           = var.family_key_copies_stage_armed
  depends_on      = [module.family_account, aws_organizations_organization.security]
}

output "family_key_copies" {
  description = "What the identity service is configured with for the copies of its keys, per environment (no credentials)."
  value = {
    stage = try(module.family_key_copies_stage["stage"].copies, null)
  }
}
