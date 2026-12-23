# family-outside-identity.tf -- the outside watcher also asks Family's staging identity service (dolphin-labs #8192).
#
# It is a Cloudflare Worker: nothing in AWS runs it, so nothing in AWS would notice it gone. The first watcher's two
# functions ask GET /health over IPv4 and IPv6 each minute. The second region's copy does not.
#   - not answering: no healthy answer (200) for 5 minutes, over either. Sends once, and once when it is over.
#   - a promise late: it answers, and says that deleted people's fingerprints have outlasted their day, or that its
#     dates failed (PromiseLate), for 15 minutes.
#   - birth dates not opened (DatesWaiting: waiting or failed), 2 readings in a row; over when they are ok again.
#   - a household not closed: a person's access was ended and Family has not closed the household, or the service
#     cannot tell (HouseholdOpen), 3 readings in a row. Until family_outside_household_closing_expected only "late" and
#     "failed" count; from then on anything but "ok" does. Turn it on with Family's key on the service.
# The health address is behind Cloudflare Access. The watcher has a service token of its own, which opens that hostname
# and nothing else (the policy is on the application in family-identity-stage.tf).
#
# COST: about $3 a month (6 metrics, 7 alarms and the one over two of them).

variable "family_outside_household_closing_expected" {
  type        = bool
  default     = false
  description = "Family's key is set on the staging identity service: /health must say householdClosing ok."
}

locals {
  family_outside_identity_site = "identity-staging"
  family_outside_identity_asks = [{
    site = local.family_outside_identity_site, service = "identity", host = local.family_identity_stage_hostname,
    path = "/health", status = 200, says = {}, promises = true, closing = var.family_outside_household_closing_expected,
    headers = {
      "CF-Access-Client-Id"     = cloudflare_zero_trust_access_service_token.family_outside_identity.client_id
      "CF-Access-Client-Secret" = cloudflare_zero_trust_access_service_token.family_outside_identity.client_secret
    }
  }]
  # What the first watcher's functions ask: Family, as both regions do, and the identity service.
  family_outside_asks_here = jsonencode(concat(jsondecode(local.family_outside_asks), local.family_outside_identity_asks))
}

resource "cloudflare_zero_trust_access_service_token" "family_outside_identity" {
  account_id = var.cloudflare_account_id
  name       = "dolphin-labs-family-identity-stage-watcher"
  duration   = "8760h"
}

resource "cloudflare_zero_trust_access_policy" "family_outside_identity" {
  account_id       = var.cloudflare_account_id
  name             = "Family staging identity watcher"
  decision         = "non_identity"
  session_duration = "24h"

  include = [{
    service_token = {
      token_id = cloudflare_zero_trust_access_service_token.family_outside_identity.id
    }
  }]
}

resource "aws_cloudwatch_metric_alarm" "family_outside_identity" {
  for_each            = local.family_outside_networks
  alarm_name          = "family-${local.family_outside_identity_site}-${lower(each.key)}-silent"
  alarm_description   = "Family's staging identity service has not answered healthy over ${each.key} for 5 minutes. The log of the function family-outside-${lower(each.key)} says what was wrong. Sends nothing itself (family-outside-identity.tf)."
  namespace           = "FamilyOutside"
  metric_name         = "Answered"
  statistic           = "Maximum"
  period              = 60
  evaluation_periods  = 5
  comparison_operator = "LessThanThreshold"
  threshold           = 1
  treat_missing_data  = "breaching"
  dimensions = {
    Site    = local.family_outside_identity_site
    Service = "identity"
    Network = each.key
  }
}

resource "aws_cloudwatch_composite_alarm" "family_outside_identity" {
  alarm_name        = "family-${local.family_outside_identity_site}-not-answering"
  alarm_description = "Family's staging identity service has not answered healthy from outside for 5 minutes. The log of the functions family-outside-ipv4 and -ipv6 says why (and, at 503, which part). A status 302 or 403 is Access refusing the watcher: its token lasts a year, and terraform apply -replace=cloudflare_zero_trust_access_service_token.family_outside_identity makes a new one. The service is the Worker family-identity-stage (dolphin-labs services/identity)."
  alarm_rule        = join(" OR ", [for key in sort(keys(aws_cloudwatch_metric_alarm.family_outside_identity)) : "ALARM(\"${aws_cloudwatch_metric_alarm.family_outside_identity[key].alarm_name}\")"])
  alarm_actions     = [aws_sns_topic.cost_alerts.arn]
  ok_actions        = [aws_sns_topic.cost_alerts.arn]
}

resource "aws_cloudwatch_metric_alarm" "family_outside_identity_promise" {
  alarm_name          = "family-${local.family_outside_identity_site}-promise-late"
  alarm_description   = "Family's staging identity service says a deleted person's fingerprints have outlasted their day, or its dates failed. Due the same day. GET /health says which (index, dates)."
  namespace           = "FamilyOutside"
  metric_name         = "PromiseLate"
  statistic           = "Maximum"
  period              = 60
  evaluation_periods  = 15
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = 1
  treat_missing_data  = "ignore" # not answering: the alarm above speaks
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
  dimensions          = { Site = local.family_outside_identity_site }
}

resource "aws_cloudwatch_metric_alarm" "family_outside_identity_household" {
  alarm_name          = "family-${local.family_outside_identity_site}-household-not-closed"
  alarm_description   = "A person's access was ended and Family has not closed the household, or the identity service cannot tell. The keys go out again after an hour: look now. The identity Worker's log names the household (an id that names nobody): 'has not closed a household'."
  namespace           = "FamilyOutside"
  metric_name         = "HouseholdOpen"
  statistic           = "Maximum"
  period              = 60
  evaluation_periods  = 3
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = 1
  treat_missing_data  = "ignore" # not answering: the alarm on that speaks
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
  dimensions          = { Site = local.family_outside_identity_site }
}

# The identity host has a certificate of its own, not Family's.
resource "aws_cloudwatch_metric_alarm" "family_outside_identity_certificate" {
  for_each            = toset(["14", "7"])
  alarm_name          = "family-${local.family_outside_identity_site}-certificate-under-${each.key}-days"
  alarm_description   = "The public certificate of ${local.family_identity_stage_hostname} has under ${each.key} days left and has not renewed. Look at it in Cloudflare."
  namespace           = "FamilyOutside"
  metric_name         = "CertificateDays"
  statistic           = "Minimum"
  period              = 60
  evaluation_periods  = 5
  comparison_operator = "LessThanThreshold"
  threshold           = tonumber(each.key)
  treat_missing_data  = "ignore"
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
  dimensions          = { Site = local.family_outside_identity_site }
}

resource "aws_cloudwatch_metric_alarm" "family_outside_identity_dates" {
  alarm_name          = "family-${local.family_outside_identity_site}-dates-waiting"
  alarm_description   = "Family's staging identity service has said dates: waiting or failed at two readings in a row (the service looks at most once a minute, so both may show one look). While it does, what needs a birth date is refused. The Worker's log says why the dates could not be opened."
  namespace           = "FamilyOutside"
  metric_name         = "DatesWaiting"
  statistic           = "Maximum"
  period              = 60
  evaluation_periods  = 2
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = 1
  treat_missing_data  = "ignore" # not answering: the alarm on that speaks
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
  dimensions          = { Site = local.family_outside_identity_site }
}
