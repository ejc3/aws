# family-identity-mail.tf
#
# The role with which Family's identity service (dolphin-labs services/identity) sends its sign-in codes, from
# modules/family-identity-mail. Staging only. The sending domain and its address are the app account's
# (family-account.tf, `email_sender`), the ones Family's API sends from today.

module "family_identity_mail_stage" {
  # On and off with the broker, whose federation provider it trusts.
  for_each   = module.family_key_broker_stage
  source     = "./modules/family-identity-mail"
  providers  = { aws = aws.family }
  name       = "family-stage"
  account_id = module.family_account.account_id
  sender     = module.family_account.pointer.email
  # Once the address sends with a configuration set, SES asks for a right on both. The role has it from the moment the set exists.
  configuration_set_arn = one(aws_sesv2_configuration_set.family_staging[*].arn)
  federation = {
    oidc_provider_arn = each.value.broker.oidc_provider_arn
    audience          = each.value.broker.audience
    subject           = each.value.broker.subject
  }
}

output "family_identity_mail" {
  description = "What the identity service is configured with to send its codes, per environment (no credentials)."
  value = {
    stage = try(module.family_identity_mail_stage["stage"].mail, null)
  }
}
