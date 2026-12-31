# lights-accounts-stage-mail.tf
#
# The DNS records of the domain from which Lights' accounts on staging send sign-in codes (lights-accounts-stage.tf). The domain at Amazon,
# the role that sends and its configuration set are dolphin-labs-hq/dolphin-aws's (lights-accounts-stage.tf there,
# `lights_accounts_stage_mail_enabled`), in the Dolphin account; the zone is here. That role can mail Amazon's mailbox simulator and
# nobody else, and its set's sending is made off.
#
# Off with lights_accounts_stage_mail_dns_enabled. On, it reads the three DKIM tokens from the domain itself, the same as dolphin-aws' output
# `lights_accounts_stage_dkim_tokens`. They are public. Before dolphin-aws has made the domain the plan fails and changes nothing.

locals {
  lights_accounts_stage_mail = {
    domain = "lights-mail.dolphin-labs.dev"
    bounce = "bounce.lights-mail.dolphin-labs.dev"
  }
  lights_accounts_stage_mail_dns = toset(var.lights_accounts_stage_mail_dns_enabled ? ["stage"] : [])
}

data "aws_sesv2_email_identity" "lights_accounts_stage" {
  for_each       = local.lights_accounts_stage_mail_dns
  provider       = aws.dolphin
  email_identity = local.lights_accounts_stage_mail.domain
}

# Easy DKIM always issues three tokens.
resource "cloudflare_dns_record" "lights_accounts_stage_dkim" {
  count   = var.lights_accounts_stage_mail_dns_enabled ? 3 : 0
  zone_id = var.dolphin_zone_id
  name    = "${data.aws_sesv2_email_identity.lights_accounts_stage["stage"].dkim_signing_attributes[0].tokens[count.index]}._domainkey.${local.lights_accounts_stage_mail.domain}"
  type    = "CNAME"
  content = "${data.aws_sesv2_email_identity.lights_accounts_stage["stage"].dkim_signing_attributes[0].tokens[count.index]}.dkim.amazonses.com"
  proxied = false
  ttl     = 1
  comment = "SES Easy DKIM for Lights' staging accounts; lights-accounts-stage-mail.tf"
}

resource "cloudflare_dns_record" "lights_accounts_stage_mail_from_mx" {
  for_each = local.lights_accounts_stage_mail_dns
  zone_id  = var.dolphin_zone_id
  name     = local.lights_accounts_stage_mail.bounce
  type     = "MX"
  content  = "feedback-smtp.us-west-1.amazonses.com"
  priority = 10
  proxied  = false
  ttl      = 1
  comment  = "SES custom MAIL FROM (bounces) for Lights' staging accounts; lights-accounts-stage-mail.tf"
}

resource "cloudflare_dns_record" "lights_accounts_stage_mail_from_spf" {
  for_each = local.lights_accounts_stage_mail_dns
  zone_id  = var.dolphin_zone_id
  name     = local.lights_accounts_stage_mail.bounce
  type     = "TXT"
  content  = "\"v=spf1 include:amazonses.com ~all\""
  proxied  = false
  ttl      = 1
  comment  = "SPF of the SES MAIL FROM domain of Lights' staging accounts; lights-accounts-stage-mail.tf"
}
