# costume-accounts-stage-mail.tf
#
# The domain and the role with which Costume Party's accounts on staging send sign-in codes (costume-accounts-stage.tf). The role is
# modules/family-identity-mail's: one call, from one address, with one configuration set, to one domain. The domain is Costume's own,
# apart from Family's, in the Dolphin account.
#
# It may mail Amazon's own mailbox simulator and nobody else: Costume has no test inbox yet, and the service never sends staging's mail
# to a person. A test inbox for Costume changes local.costume_accounts_stage_mail.only_to.
#
# THE SWITCH. The set's sending is made OFF, and Terraform leaves that field alone afterwards, as Family's (family-identity-mail.tf).

locals {
  costume_accounts_stage_mail = {
    domain  = "costume-mail.dolphin-labs.dev"
    from    = "sign-in"
    bounce  = "bounce.costume-mail.dolphin-labs.dev"
    only_to = "simulator.amazonses.com"
  }
  # On with its own switch, where the keys are: the role trusts the same federation provider.
  costume_accounts_stage_mail_on = var.costume_accounts_stage_mail_enabled ? module.costume_key_broker_stage : {}
}

resource "aws_sesv2_configuration_set" "costume_accounts_stage" {
  for_each               = local.costume_accounts_stage_mail_on
  provider               = aws.dolphin
  configuration_set_name = "costume-stage-accounts"

  sending_options {
    sending_enabled = false
  }

  lifecycle {
    # sending_options is the switch; delivery_options as family-identity-mail.tf says.
    ignore_changes = [sending_options, delivery_options]
  }
}

resource "aws_sesv2_email_identity" "costume_accounts_stage" {
  for_each       = local.costume_accounts_stage_mail_on
  provider       = aws.dolphin
  email_identity = local.costume_accounts_stage_mail.domain
  # A mail that names no set goes with this one too, so the switch stops every mail from this domain.
  configuration_set_name = aws_sesv2_configuration_set.costume_accounts_stage[each.key].configuration_set_name
  tags                   = { Name = local.costume_accounts_stage_mail.domain, App = "costume", Managed = "terraform" }
}

resource "aws_sesv2_email_identity_mail_from_attributes" "costume_accounts_stage" {
  for_each               = local.costume_accounts_stage_mail_on
  provider               = aws.dolphin
  email_identity         = aws_sesv2_email_identity.costume_accounts_stage[each.key].email_identity
  mail_from_domain       = local.costume_accounts_stage_mail.bounce
  behavior_on_mx_failure = "USE_DEFAULT_VALUE"
}

# Easy DKIM always issues three tokens; count, not for_each, because they are known only after the identity exists.
resource "cloudflare_dns_record" "costume_accounts_stage_dkim" {
  count   = var.costume_accounts_stage_mail_enabled ? 3 : 0
  zone_id = var.dolphin_zone_id
  name    = "${aws_sesv2_email_identity.costume_accounts_stage["stage"].dkim_signing_attributes[0].tokens[count.index]}._domainkey.${local.costume_accounts_stage_mail.domain}"
  type    = "CNAME"
  content = "${aws_sesv2_email_identity.costume_accounts_stage["stage"].dkim_signing_attributes[0].tokens[count.index]}.dkim.amazonses.com"
  proxied = false
  ttl     = 1
  comment = "SES Easy DKIM for Costume Party's staging accounts; costume-accounts-stage-mail.tf"
}

resource "cloudflare_dns_record" "costume_accounts_stage_mail_from_mx" {
  for_each = local.costume_accounts_stage_mail_on
  zone_id  = var.dolphin_zone_id
  name     = local.costume_accounts_stage_mail.bounce
  type     = "MX"
  content  = "feedback-smtp.us-west-1.amazonses.com"
  priority = 10
  proxied  = false
  ttl      = 1
  comment  = "SES custom MAIL FROM (bounces) for Costume Party's staging accounts; costume-accounts-stage-mail.tf"
}

resource "cloudflare_dns_record" "costume_accounts_stage_mail_from_spf" {
  for_each = local.costume_accounts_stage_mail_on
  zone_id  = var.dolphin_zone_id
  name     = local.costume_accounts_stage_mail.bounce
  type     = "TXT"
  content  = "\"v=spf1 include:amazonses.com ~all\""
  proxied  = false
  ttl      = 1
  comment  = "SPF of the SES MAIL FROM domain of Costume Party's staging accounts; costume-accounts-stage-mail.tf"
}

module "costume_identity_mail_stage" {
  for_each   = local.costume_accounts_stage_mail_on
  source     = "./modules/family-identity-mail"
  providers  = { aws = aws.dolphin }
  name       = "costume-stage"
  account_id = local.dolphin_account_id
  sender = {
    identity_arn = aws_sesv2_email_identity.costume_accounts_stage[each.key].arn
    from         = "${local.costume_accounts_stage_mail.from}@${local.costume_accounts_stage_mail.domain}"
  }
  configuration_set_arn = aws_sesv2_configuration_set.costume_accounts_stage[each.key].arn
  only_to               = local.costume_accounts_stage_mail.only_to
  federation = {
    oidc_provider_arn = each.value.broker.oidc_provider_arn
    audience          = each.value.broker.audience
    subject           = each.value.broker.subject
  }
}

output "costume_accounts_stage_mail" {
  description = "What dolphin-labs' env.costume is configured with to send its codes (no credentials)."
  value = try(merge(module.costume_identity_mail_stage["stage"].mail, {
    set     = aws_sesv2_configuration_set.costume_accounts_stage["stage"].configuration_set_name
    only_to = local.costume_accounts_stage_mail.only_to
  }), null)
}
