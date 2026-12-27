# family-identity-mail.tf
#
# The role with which Family's identity service (dolphin-labs services/identity) sends its sign-in codes, from
# modules/family-identity-mail. Staging only. The sending domain and its address are the app account's
# (family-account.tf, `email_sender`), the ones Family's API sends from today.
#
# It mails Family's test inbox (family-stage-test-inbox.tf) and nobody else (ejc3/aws#1647), and only with a configuration set of
# its own, so that its mails are counted apart from Family's and can be stopped alone.
#
# THE SWITCH. The set's sending is made OFF, and Terraform leaves that field alone afterwards: no apply turns it on or off. The role
# `family-stage-identity-mail-switch` does, for the owner's session on the dev box (README, "Family's identity service: its mails").
# While it is off SES refuses each of these mails, the codes to sign in with included, and the service sends what waits later.

locals {
  # On and off with the broker, whose federation provider the role trusts, with staging's alarms, which these mails need, and with the
  # address's own set (family-staging-alerts.tf). Without that one a mail that names no set would need a right on the address alone, which
  # this role has, and the switch wouldn't stop it.
  family_identity_mail = var.family_staging_alerts_enabled && var.family_staging_sign_in_events_enabled ? module.family_key_broker_stage : {}
  family_identity_mail_alarms = {
    complained = { metric = "Complaint", count = 1, minutes = 5, says = "Somebody marked a mail of the identity service's as unwanted" }
    bounced    = { metric = "Bounce", count = 2, minutes = 60, says = "2 mails of the identity service's or more bounced within an hour" }
  }
}

resource "aws_sesv2_configuration_set" "family_identity_stage" {
  for_each               = local.family_identity_mail
  provider               = aws.family
  configuration_set_name = "family-stage-identity"

  sending_options {
    sending_enabled = false
  }

  lifecycle {
    # sending_options is the switch. delivery_options as #1680: Amazon answers with ones nobody set, `max_delivery_seconds = 0`
    # among them, and the provider takes no 0 (#1676). So a plan doesn't show one set by hand either.
    ignore_changes = [sending_options, delivery_options]
  }
}

resource "aws_sesv2_configuration_set_event_destination" "family_identity_stage" {
  for_each               = local.family_identity_mail
  provider               = aws.family
  configuration_set_name = aws_sesv2_configuration_set.family_identity_stage[each.key].configuration_set_name
  event_destination_name = "counts"

  event_destination {
    enabled = true
    # Bounces and complaints alone: matches the alarms below and what family-watch-accounts.py allows.
    matching_event_types = ["BOUNCE", "COMPLAINT"]
    # Counts by set only: no address and no message reaches CloudWatch.
    cloud_watch_destination {
      dimension_configuration {
        dimension_name          = "ses:configuration-set"
        dimension_value_source  = "MESSAGE_TAG"
        default_dimension_value = "none"
      }
    }
  }
}

resource "aws_cloudwatch_metric_alarm" "family_identity_mail" {
  for_each            = length(local.family_identity_mail) > 0 ? local.family_identity_mail_alarms : {}
  provider            = aws.family
  alarm_name          = "family-staging-identity-mail-${each.key}"
  alarm_description   = "${each.value.says}. They go to Family's test inbox alone, so one that comes back is a fault of ours. Look in SES (Family staging account, us-west-1), and turn the set's sending off if it goes on."
  namespace           = "AWS/SES"
  metric_name         = each.value.metric
  dimensions          = { "ses:configuration-set" = one(values(aws_sesv2_configuration_set.family_identity_stage)).configuration_set_name }
  statistic           = "Sum"
  period              = each.value.minutes * 60
  evaluation_periods  = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = each.value.count
  treat_missing_data  = "notBreaching" # no event, no metric
  alarm_actions       = [module.family_staging_alerts[0].ingress_topic_arn]
  ok_actions          = [module.family_staging_alerts[0].ingress_topic_arn]
}

module "family_identity_mail_stage" {
  for_each   = local.family_identity_mail
  source     = "./modules/family-identity-mail"
  providers  = { aws = aws.family }
  name       = "family-stage"
  account_id = module.family_account.account_id
  sender     = module.family_account.pointer.email
  # SES asks for a right on the address and on the set a mail names. One that names none goes with the address's own set
  # (family-staging-alerts.tf), on which the role has no right.
  configuration_set_arn = aws_sesv2_configuration_set.family_identity_stage[each.key].arn
  only_to               = local.family_stage_test_inbox.domain
  federation = {
    oidc_provider_arn = each.value.broker.oidc_provider_arn
    audience          = each.value.broker.audience
    subject           = each.value.broker.subject
  }
}

# Asked of IAM once the role has its policy: what it may send, and what it may not.
locals {
  family_identity_mail_from = "${local.family_email_sender.from_local_part}@${local.family_email_sender.domain}"
  family_identity_mail_asks = {
    test_inbox = { may = true, own_set = true, to = ["check+example@${local.family_stage_test_inbox.domain}"] }
    stranger   = { may = false, own_set = true, to = ["somebody@example.com"] }
    both       = { may = false, own_set = true, to = ["check+example@${local.family_stage_test_inbox.domain}", "somebody@example.com"] }
    lookalike  = { may = false, own_set = true, to = ["somebody@${local.family_stage_test_inbox.domain}.example.com"] }
    nobody     = { may = false, own_set = true, to = [] }
    other_set  = { may = false, own_set = false, to = ["check+example@${local.family_stage_test_inbox.domain}"] }
  }
}

data "aws_iam_principal_policy_simulation" "family_identity_mail" {
  for_each          = length(local.family_identity_mail) > 0 ? local.family_identity_mail_asks : {}
  provider          = aws.family
  policy_source_arn = module.family_identity_mail_stage["stage"].mail.role_arn
  action_names      = ["ses:SendEmail"]
  resource_arns = [
    module.family_account.pointer.email.identity_arn,
    each.value.own_set ? aws_sesv2_configuration_set.family_identity_stage["stage"].arn : aws_sesv2_configuration_set.family_staging[0].arn,
    aws_sesv2_email_identity.family_stage_test_inbox_recipient.arn,
  ]

  context {
    key    = "ses:FromAddress"
    type   = "string"
    values = [local.family_identity_mail_from]
  }

  dynamic "context" {
    for_each = length(each.value.to) > 0 ? [each.value.to] : []
    content {
      key    = "ses:Recipients"
      type   = "stringList"
      values = context.value
    }
  }

  # The simulator has no Region of its own, and without one the account's rule on Regions refuses everything.
  context {
    key    = "aws:RequestedRegion"
    type   = "string"
    values = [local.family_primary_region]
  }

  # with its policy, not only its name
  depends_on = [module.family_identity_mail_stage]

  lifecycle {
    postcondition {
      condition     = self.all_allowed == each.value.may
      error_message = "The identity service's role: ${each.key} should ${each.value.may ? "be allowed" : "be refused"}, and isn't."
    }
  }
}

# Whoever may turn that set's sending on and off, and see how it stands. It can do nothing else, and there is none in production.
resource "aws_iam_role" "family_identity_mail_switch" {
  for_each             = local.family_identity_mail
  provider             = aws.family
  name                 = "family-stage-identity-mail-switch"
  description          = "Turns the sending of the staging identity service's mails on and off (ejc3/aws family-identity-mail.tf)."
  max_session_duration = 3600
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "TheOwnersSessionOnTheDevBox"
      Effect    = "Allow"
      Principal = { AWS = aws_iam_role.nextjs_dev.arn }
      Action    = "sts:AssumeRole"
      Condition = { StringEquals = { "aws:userid" = local.family_apple_owner_session } }
    }]
  })
  tags = { Name = "family-stage-identity-mail-switch", Managed = "terraform" }
}

resource "aws_iam_role_policy" "family_identity_mail_switch" {
  for_each = local.family_identity_mail
  provider = aws.family
  name     = "one-sets-sending"
  role     = aws_iam_role.family_identity_mail_switch[each.key].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "TheOneSetsSending"
      Effect   = "Allow"
      Action   = ["ses:GetConfigurationSet", "ses:PutConfigurationSetSendingOptions"]
      Resource = aws_sesv2_configuration_set.family_identity_stage[each.key].arn
    }]
  })
}

output "family_identity_mail" {
  description = "What the identity service is configured with to send its codes, per environment (no credentials)."
  value = {
    stage = try(merge(module.family_identity_mail_stage["stage"].mail, {
      set     = aws_sesv2_configuration_set.family_identity_stage["stage"].configuration_set_name
      only_to = local.family_stage_test_inbox.domain
    }), null)
  }
}
