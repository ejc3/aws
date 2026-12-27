# family-identity-prod.tf
#
# What Family's production identity service (dolphin-labs services/identity, env.production) needs in AWS beside its keys and locks
# (family-key-broker.tf, family-key-locks.tf): the role it sends its mails with. The copies of its keys are the backup account's.
# OFF with production's broker, whose issuer isn't decided yet.

module "family_identity_mail_prod" {
  # With the broker, whose federation provider it trusts, and once production has an address to mail from (step 3).
  for_each              = { for env, broker in module.family_key_broker_prod : env => broker if var.family_production_email_enabled }
  source                = "./modules/family-identity-mail"
  providers             = { aws = aws.family_prod }
  name                  = "family-prod"
  account_id            = module.family_prod_account.account_id
  sender                = module.family_prod_account.pointer.email
  configuration_set_arn = module.family_production_email[0].configuration_set.arn # it counts what comes back, and production's alarms read it
  # The made-up people's domain, while their mailbox is on (family-production-test-inbox.tf).
  recipient_identity_arns = aws_sesv2_email_identity.family_production_test_inbox_recipient[*].arn
  # Real people: the owner types them (scripts/family-identity-prod-names.sh) and each confirms with Amazon, so none is
  # named here. Needed for as long as this account is in Amazon's sandbox.
  confirmed_people = true
  federation = {
    oidc_provider_arn = each.value.broker.oidc_provider_arn
    audience          = each.value.broker.audience
    subject           = each.value.broker.subject
  }
}

output "family_identity_mail_prod" {
  description = "What production's identity service is configured with to send its mails (no credentials)."
  value       = try(module.family_identity_mail_prod["prod"].mail, null)
}
