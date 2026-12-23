# family-staging-alerts.tf -- the way to the owner for alarms in Family's staging account, and the alarms on its sign-in
# mail (dolphin-labs #8192). Staging gets them first; production has its own path (family-production-alerts.tf).
#
# TWO SWITCHES, turned on in this order, because the API's task may send on a configuration set only once it has been told:
#   1. family_staging_alerts_enabled: the alert topics with email and Telegram (modules/family-alerts), the configuration
#      set, and its alarms. One confirmation email goes to the owner: announce it first.
#   2. dolphin-labs apps/family/infra/apps/family, applied with alerts_topic_arn (this file's output; its own alarms) and
#      sign_in.ses_configuration_set_arn (the set's ARN).
#   3. family_staging_sign_in_events_enabled: the sending identity uses the set, and the alarms on mail see something.
#      The plan fails unless the API's task role may already send on the set: a dolphin-labs checkout from before these
#      inputs drops them without a word, and every code would then be refused.
# To undo, in the opposite order: switch 3 off before the staging stack ever stops naming the set.
# Each new alarm sends one "OK" as it is made: announce those with the confirmation email.
#
# COST: under $2 a month (2 alarms, a few custom metrics, two functions that run only for a message).

variable "family_staging_alerts_enabled" {
  type        = bool
  default     = false
  description = "Create Family staging's alert path and the alarms on its sign-in mail."
}

variable "family_staging_sign_in_events_enabled" {
  type        = bool
  default     = false
  description = "Make the staging sending identity use the configuration set. Only after the API's task may send on it."
  validation {
    condition     = !var.family_staging_sign_in_events_enabled || var.family_staging_alerts_enabled
    error_message = "family_staging_sign_in_events_enabled needs family_staging_alerts_enabled."
  }
}

variable "family_staging_alert_telegram_secret_arn" {
  type        = string
  default     = null
  description = "Exact ARN, in Family's staging account, of the owner-provisioned Telegram target secret."
}

module "family_staging_alerts" {
  count  = var.family_staging_alerts_enabled ? 1 : 0
  source = "./modules/family-alerts"
  providers = {
    aws = aws.family
  }
  account_id          = module.family_account.account_id
  account_name        = "staging"
  region              = local.family_primary_region
  email_endpoint      = var.family_prod_alert_email # the same owner
  telegram_secret_arn = var.family_staging_alert_telegram_secret_arn
}

resource "aws_sesv2_configuration_set" "family_staging" {
  count                  = var.family_staging_alerts_enabled ? 1 : 0
  provider               = aws.family
  configuration_set_name = "family-staging-sign-in"
}

resource "aws_sesv2_configuration_set_event_destination" "family_staging" {
  count                  = var.family_staging_alerts_enabled ? 1 : 0
  provider               = aws.family
  configuration_set_name = aws_sesv2_configuration_set.family_staging[0].configuration_set_name
  event_destination_name = "counts"

  event_destination {
    enabled              = true
    matching_event_types = ["BOUNCE", "DELIVERY_DELAY"]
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

# Mail SES refuses as it is asked publishes no event (its "Reject" is only a virus): the app's own alarm on a code
# that could not be sent is what tells of that.
locals {
  family_staging_mail_alarms = !var.family_staging_alerts_enabled ? {} : {
    bounced = { metric = "Bounce", count = 3, minutes = 15, says = "3 sign-in codes or more bounced within 15 minutes" }
    delayed = { metric = "DeliveryDelay", count = 3, minutes = 15, says = "3 sign-in codes or more were delayed within 15 minutes" }
  }
}

resource "aws_cloudwatch_metric_alarm" "family_staging_mail" {
  for_each            = local.family_staging_mail_alarms
  provider            = aws.family
  alarm_name          = "family-staging-mail-${each.key}"
  alarm_description   = "${each.value.says}. Whoever asked for one may not be able to sign in. Look in SES (Family staging account, us-west-1)."
  namespace           = "AWS/SES"
  metric_name         = each.value.metric
  dimensions          = { "ses:configuration-set" = aws_sesv2_configuration_set.family_staging[0].configuration_set_name }
  statistic           = "Sum"
  period              = each.value.minutes * 60
  evaluation_periods  = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = each.value.count
  treat_missing_data  = "notBreaching" # no event, no metric
  alarm_actions       = [module.family_staging_alerts[0].ingress_topic_arn]
  ok_actions          = [module.family_staging_alerts[0].ingress_topic_arn]
}

# Asked of IAM before the identity is moved to the set: may the API's task send on it, from its own address?
data "aws_iam_principal_policy_simulation" "family_staging_task_email" {
  count             = var.family_staging_sign_in_events_enabled ? 1 : 0
  provider          = aws.family
  policy_source_arn = "arn:aws:iam::${module.family_account.account_id}:role/family-task"
  action_names      = ["ses:SendEmail"]
  resource_arns     = [aws_sesv2_configuration_set.family_staging[0].arn]

  context {
    key    = "ses:FromAddress"
    type   = "string"
    values = ["${local.family_email_sender.from_local_part}@${local.family_email_sender.domain}"]
  }

  lifecycle {
    postcondition {
      condition     = self.all_allowed
      error_message = "The API's task may not send on family-staging-sign-in yet: apply dolphin-labs's staging stack with sign_in.ses_configuration_set_arn first."
    }
  }
}

output "family_staging_alerts" {
  description = "What dolphin-labs's staging stack is given: alerts_topic_arn and sign_in.ses_configuration_set_arn."
  value = var.family_staging_alerts_enabled ? {
    alerts_topic_arn          = module.family_staging_alerts[0].ingress_topic_arn
    ses_configuration_set_arn = aws_sesv2_configuration_set.family_staging[0].arn
  } : null
}
